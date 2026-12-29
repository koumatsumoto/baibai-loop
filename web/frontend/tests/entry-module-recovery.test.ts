import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { describe, expect, it, vi } from 'vitest'

const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8')
const script = html.match(/<script id="entry-module-recovery">([\s\S]*?)<\/script>/)?.[1] ?? ''
const template = html.match(/<template id="entry-module-failure">([\s\S]*?)<\/template>/)?.[1] ?? ''

class ScriptElement {
  type: string
  src: string

  constructor(type: string, src = '/assets/index-sample.js') {
    this.type = type
    this.src = src
  }
}

// Fixture the exact inline code, not a browser. Parser-inserted modules have
// their error event after the document is parsed, before DOMContentLoaded.
function fixture(mounted = false) {
  let hasChildren = mounted
  type Handler = (event: { target: unknown }) => void
  const handlers = new Map<string, Handler>()
  const reload = vi.fn()
  const button = { addEventListener: vi.fn() }
  const content = { cloneNode: vi.fn(() => ({ fragment: true })) }
  const root = {
    hasChildNodes: () => hasChildren,
    replaceChildren: vi.fn(() => { hasChildren = true }),
    querySelector: vi.fn(() => button),
  }
  const document = {
    addEventListener: vi.fn((name: string, handler: Handler) => handlers.set(name, handler)),
    removeEventListener: vi.fn((name: string, handler: Handler) => {
      if (handlers.get(name) === handler) handlers.delete(name)
    }),
    getElementById: (id: string) => id === 'root' ? root : id === 'entry-module-failure' ? { content } : null,
  }
  runInNewContext(script, { document, window: { location: { reload } }, HTMLScriptElement: ScriptElement })
  const dispatch = (name: string, target: unknown = null) => handlers.get(name)?.({ target })
  return { root, content, document, reload, button, dispatch, handlers }
}

describe('initial module recovery', () => {
  it('keeps the root empty during a normal startup and the recovery markup inert', () => {
    expect(html).toContain('<div id="root"></div>')
    expect(script).not.toBe('')
    expect(template).toContain('この画面を表示できませんでした')
    expect(template).toMatch(/<button\b[^>]*type="button"[^>]*>ページを再読み込み<\/button>/)
    const app = fixture()
    app.dispatch('DOMContentLoaded')
    expect(app.root.replaceChildren).not.toHaveBeenCalled()
    expect(app.reload).not.toHaveBeenCalled()
    expect(app.handlers.has('error')).toBe(false)
  })

  it('offers manual reload only for a failed external module before the root is mounted', () => {
    const app = fixture()
    const error = app.handlers.get('error')
    expect(app.document.addEventListener).toHaveBeenCalledWith('error', error, true)
    app.dispatch('error', new ScriptElement('module'))
    expect(app.content.cloneNode).toHaveBeenCalledExactlyOnceWith(true)
    expect(app.root.replaceChildren).toHaveBeenCalledExactlyOnceWith({ fragment: true })
    expect(app.reload).not.toHaveBeenCalled()
    app.dispatch('error', new ScriptElement('module'))
    expect(app.root.replaceChildren).toHaveBeenCalledOnce()
    expect(app.button.addEventListener).toHaveBeenCalledWith('click', expect.any(Function), { once: true })
    app.button.addEventListener.mock.lastCall![1]()
    expect(app.reload).toHaveBeenCalledOnce()
    app.dispatch('DOMContentLoaded')
    expect(app.document.removeEventListener).toHaveBeenCalledWith('error', error, true)
  })

  it('does not overwrite a mounted route or treat styles, images, inline scripts, or late errors as startup failures', () => {
    const empty = fixture()
    for (const target of [{tagName: 'LINK'}, {tagName: 'IMG'}, new ScriptElement('classic'), new ScriptElement('module', '')]) {
      empty.dispatch('error', target)
    }
    empty.dispatch('DOMContentLoaded')
    empty.dispatch('error', new ScriptElement('module'))
    expect(empty.root.replaceChildren).not.toHaveBeenCalled()
    expect(empty.reload).not.toHaveBeenCalled()
    const mounted = fixture(true)
    mounted.dispatch('error', new ScriptElement('module'))
    expect(mounted.root.replaceChildren).not.toHaveBeenCalled()
    expect(mounted.reload).not.toHaveBeenCalled()
  })
})
