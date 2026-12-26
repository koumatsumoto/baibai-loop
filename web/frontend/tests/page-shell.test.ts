import { Children, createElement, isValidElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Route, Routes, useRoutes } from 'react-router'
import { expect, it, vi } from 'vitest'

import { AppLayout } from '../src/components/AppLayout'
import { PortfolioReadScope } from '../src/api/use-dashboard'
import { InfoHint } from '../src/components/InfoHint'
import { LoadingPage } from '../src/components/LoadingIndicator'
import { PageShell } from '../src/components/PageShell'
import { PageState } from '../src/components/PageState'
import { RouteErrorBoundary } from '../src/components/RouteErrorBoundary'
import { DashboardPage } from '../src/pages/DashboardPage'
import { applicationRoutes } from '../src/routes'

function renderInLayout(page: ReactNode, pathname = '/portfolio'): string {
  return renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [pathname] },
    createElement(Routes, null,
      createElement(Route, { element: createElement(AppLayout) },
        createElement(Route, { path: pathname, element: page }),
      ),
    ),
  ))
}

it.each<[string, ReactNode, string]>([
  ['dashboard loading', createElement(DashboardPage), '>資産状況</h1>'],
  ['read error', createElement(PageState, { message: '読取失敗' }), '読取失敗'],
  ['ready content', createElement(PageShell, { title: '表示内容', children: '用件' }), '用件'],
])('keeps one navigation and one main through %s', (_name, page, content) => {
  const html = renderInLayout(page)
  expect(html.match(/<nav\b/g)).toHaveLength(1)
  expect(html.match(/<main\b/g)).toHaveLength(1)
  expect(html).toContain('aria-label="メインナビゲーション"')
  expect(html).toMatch(/<a\b[^>]*aria-label="Baibai Loop ホーム"[^>]*href="\/portfolio"/)
  expect(html).not.toContain('href="/tasks"')
  expect(html).toContain('href="/portfolio"')
  expect(html).toContain(content)
  expect(html).toMatch(/<h1\b[^>]*class="[^"]*\btype-page\b[^"]*"/)
})

it('gives an unknown route the shared page title without replacing navigation', () => {
  function RoutedPage() { return useRoutes(applicationRoutes) }
  const html = renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: ['/not-a-page'] }, createElement(RoutedPage)))
  expect(html.match(/<nav\b/g)).toHaveLength(1)
  expect(html.match(/<main\b/g)).toHaveLength(1)
  expect(html).toContain('<h1 class="type-page">ページが見つかりません。</h1>')
})

it('reserves one status region for the route fallback without an initial message or spinner', () => {
  const html = renderToStaticMarkup(createElement(LoadingPage, { label: '評価を読み込んでいます' }))
  expect(html.match(/role="status"/g)).toHaveLength(1)
  expect(html).toContain('min-h-[60vh]')
  expect(html).not.toMatch(/読み込んでいます|animate-spin|<button\b|<a\b/)
})

it('uses the full-contrast focus outline on the information button', () => {
  const html = renderToStaticMarkup(createElement(InfoHint, { label: '資産と損益', children: '内訳' }))
  const button = html.match(/<button\b[^>]*>/)?.[0]
  expect(button).toContain('aria-label="資産と損益の説明"')
  expect(button).toMatch(/\bfocus-visible:outline-ring(?:\s|")/)
  expect(button).toContain('focus-visible:outline-2')
})

it('keeps navigation outside a failed route boundary', () => {
  const render = RouteErrorBoundary.prototype.render
  const failedBoundary = vi.spyOn(RouteErrorBoundary.prototype, 'render').mockImplementation(
    function (this: RouteErrorBoundary) {
      this.state = RouteErrorBoundary.getDerivedStateFromError()
      return render.call(this)
    },
  )
  try {
    const html = renderInLayout(createElement(PageState, { message: 'page content' }), '/portfolio')
    expect(html.match(/<nav\b/g)).toHaveLength(1)
    expect(html.match(/<main\b/g)).toHaveLength(1)
    expect(html).toMatch(/<a\b[^>]*aria-label="Baibai Loop ホーム"[^>]*href="\/portfolio"/)
    expect(html).not.toContain('href="/tasks"')
    expect(html).toContain('href="/portfolio"')
    expect(html).toContain('この画面を表示できませんでした')
    expect(html).not.toContain('page content')
  } finally {
    failedBoundary.mockRestore()
  }
})

it.each([
  ['/', '/'],
  ['/portfolio', '/portfolio'],
  ['/portfolio/executions', '/portfolio/executions'],
  ['/opportunities/us?assessment=abc#top', '/opportunities/us'],
])('keys the page boundary by pathname at %s', (entry, pathname) => {
  const boundaryKeys: (string | null)[] = []
  function InspectLayout() {
    const layout = AppLayout()
    Children.forEach(layout.props.children, child => {
      if (!isValidElement<{ children?: ReactNode }>(child)) return
      if (child.type === RouteErrorBoundary) boundaryKeys.push(child.key)
      if (child.type === PortfolioReadScope) {
        const page = child.props.children
        if (isValidElement(page) && page.type === RouteErrorBoundary) boundaryKeys.push(page.key)
      }
    })
    return layout
  }
  renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [entry] },
    createElement(InspectLayout),
  ))
  expect(boundaryKeys).toEqual([pathname])
})

// The owner's type and key stay fixed across sibling paths, while the nested
// route boundary still resets by pathname. Other routes cannot retain that read.
it.each([
  ['/portfolio', true], ['/portfolio/', true], ['/portfolio/executions', true],
  ['/portfolio/not-a-page', false], ['/opportunities/jp', false], ['/', false],
])('scopes the dashboard read to the actual portfolio destinations (%s)', (pathname, ownsRead) => {
  const scopes: (string | null)[] = []
  function InspectLayout() {
    const layout = AppLayout()
    Children.forEach(layout.props.children, child => {
      if (isValidElement(child) && child.type === PortfolioReadScope) scopes.push(child.key)
    })
    return layout
  }
  renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [pathname] }, createElement(InspectLayout)))
  expect(scopes).toEqual(ownsRead ? [null] : [])
})
