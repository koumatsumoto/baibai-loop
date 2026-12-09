import { createElement, isValidElement } from 'react'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, matchRoutes, MemoryRouter, Navigate, RouterProvider } from 'react-router'
import { describe, expect, it } from 'vitest'

import { AppShell } from '../src/components/AppShell'
import { ACTIONS_URL } from '../src/lib/nav'
import { applicationRoutes } from '../src/routes'

describe('shared primary navigation', () => {
  it('opens a market evaluation at home, with no account or proposal as its default', () => {
    const element = matchRoutes(applicationRoutes, '/')?.at(-1)?.route.element
    expect(isValidElement(element) && element.type).toBe(Navigate)
    expect(isValidElement(element) && element.props).toMatchObject({ replace: true, to: '/opportunities/jp' })
  })

  it.each([
    ['/opportunities/jp', '割安評価 · 日本株'],
    ['/opportunities/us', '割安評価 · 米国株'],
    ['/portfolio', '資産状況を読み込んでいます'],
    ['/proposal', '日本株の提案を読み込んでいます'],
    ['/us-proposal', '米国株の判断を読み込んでいます'],
  ])('renders the real page at %s independently', async (entry, label) => {
    const router = createMemoryRouter(applicationRoutes, { initialEntries: [entry] })
    const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
    await stream.allReady
    const html = await new Response(stream).text()
    expect(html).toContain(label)
    if (entry === '/portfolio') expect(html).toContain('保存済み提案を見る')
    if (entry.startsWith('/opportunities/')) expect(html).not.toMatch(/href="\/(us-)?proposal"|保存済み提案|買付株数|発注指値/)
    router.dispose()
  })

  it.each([
    ['/', '/opportunities/jp'],
    ['/portfolio', '/portfolio'],
    ['/portfolio/', '/portfolio'],
    ['/proposal', null],
    ['/proposal?proposal=saved-id&ticker=4755#top', null],
    ['/proposal/', null],
    ['/us-proposal', null],
    ['/us-proposal/?ignored=value', null],
    ['/proposal/unknown', null],
    ['/us-proposal/unknown', null],
    ['/nowhere', null],
    ['/tasks', null],
    ['/opportunities/jp', '/opportunities/jp'],
    ['/opportunities/us?assessment=sample', '/opportunities/us'],
  ])('shows only assessments and portfolio in primary navigation at %s', (entry, activeHref) => {
    const html = renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [entry] }, createElement(AppShell)))
    const nav = html.match(/<nav\b[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? ''
    const links = [...nav.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]

    const opportunityHref = activeHref === '/opportunities/us' ? activeHref : '/opportunities/jp'
    expect(links.map((link) => link[1].match(/href="([^"]*)"/)?.[1])).toEqual([opportunityHref, '/portfolio'])
    expect(links.map((link) => link[2].replace(/<[^>]*>/g, ''))).toEqual(['割安評価', '資産状況'])
    expect(nav).toContain('grid-cols-2')
    for (const [, attributes, contents] of links) {
      expect(attributes).toContain('min-h-10')
      expect(attributes).toContain('justify-center')
      expect(attributes).toContain('whitespace-nowrap')
      expect(attributes).toContain('focus-visible:outline-2')
      const selected = attributes.includes(`href="${activeHref}"`)
      expect(attributes.includes('aria-current="page"')).toBe(selected)
      expect(attributes).toContain('route-choice')
      expect(attributes).not.toMatch(/underline|bg-primary|before:/)
      expect(contents).toContain('aria-hidden="true"')
    }
  })
})

describe('ACTIONS_URL', () => {
  it('points at the daily batch workflow over https', () => {
    expect(ACTIONS_URL.startsWith('https://github.com/')).toBe(true)
    expect(ACTIONS_URL).toContain('cloud-daily-batch-current.yml')
  })
})
