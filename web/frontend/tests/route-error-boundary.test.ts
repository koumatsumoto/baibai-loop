import { createElement, Fragment, isValidElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { RouteErrorBoundary } from '../src/components/RouteErrorBoundary'

describe('route error fallback', () => {
  it('preserves children before an error', () => {
    const child = createElement('p', null, 'content')
    const boundary = new RouteErrorBoundary({ children: child })
    expect(boundary.render()).toBe(child)
  })

  it('offers a full reload on demand without inventing a failure cause', () => {
    const boundary = new RouteErrorBoundary({ children: null })
    boundary.state = RouteErrorBoundary.getDerivedStateFromError()
    const reload = vi.fn()
    vi.stubGlobal('window', { location: { reload } })
    try {
      const fallback = boundary.render()
      const html = renderToStaticMarkup(createElement(Fragment, null, fallback))
      expect(html).toContain('この画面を表示できませんでした')
      expect(html).toMatch(/<button\b[^>]*type="button"[^>]*>ページを再読み込み<\/button>/)
      expect(html).not.toContain('配信データがこの UI と一致していません')
      expect(reload).not.toHaveBeenCalled()

      if (!isValidElement<{ children: ReactNode }>(fallback)
        || !isValidElement<{ onClick: () => void }>(fallback.props.children)) {
        throw new Error('The route error fallback must offer a reload')
      }
      fallback.props.children.props.onClick()
      expect(reload).toHaveBeenCalledExactlyOnceWith()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
