import { createElement } from 'react'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { expect, it, vi } from 'vitest'

it.each([
  ['/portfolio', '>資産状況</h1>', '/portfolio/executions', '>約定履歴</h1>'],
  ['/portfolio/executions', '>約定履歴</h1>', '/portfolio', '>資産状況</h1>'],
])('does not suspend on the portfolio sibling after the first page resolves (%s)', async (first, firstTitle, next, nextTitle) => {
  // Start with fresh lazy component owners for either direct-link order.
  vi.resetModules()
  const routes = (await import('../src/routes')).applicationRoutes
  const router = createMemoryRouter(routes, { initialEntries: [first] })
  try {
    const initial = await renderToReadableStream(createElement(RouterProvider, { router }))
    await initial.allReady
    expect(await new Response(initial).text()).toContain(firstTitle)
    await router.navigate(next)
    // Do not await another module: the shared portfolio page must already render.
    const immediate = renderToStaticMarkup(createElement(RouterProvider, { router }))
    expect(immediate).toContain(nextTitle)
    expect(immediate).not.toContain('min-h-[60vh]')
    await router.navigate(-1)
    expect(renderToStaticMarkup(createElement(RouterProvider, { router }))).toContain(firstTitle)
  } finally {
    router.dispose()
  }
})
