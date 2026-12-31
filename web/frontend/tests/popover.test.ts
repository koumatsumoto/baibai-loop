import { createElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'

import { PopoverContent } from '../src/components/ui/popover'

// Expose the wrapper's computed classes and content without simulating Radix layout.
vi.mock('radix-ui', async original => {
  const actual = await original<typeof import('radix-ui')>()
  return {
    ...actual,
    Popover: {
      ...actual.Popover,
      Portal: ({ children }: { children: ReactNode }) => children,
      Content: ({ children, className }: { children: ReactNode; className: string }) =>
        createElement('div', { className }, children),
    },
  }
})

it.each([
  { caller: '情報アイコン', classes: undefined, width: 'w-72 max-w-(--radix-popover-content-available-width)' },
  { caller: 'システム情報', classes: 'w-[23rem] max-w-[calc(100vw-1.5rem)]', width: 'w-[23rem] max-w-[calc(100vw-1.5rem)]' },
  { caller: '業種', classes: 'w-auto max-w-64 px-3 py-2', width: 'w-auto max-w-64' },
])('keeps $caller content within the available height and preserves its width', ({ classes, width }) => {
  const html = renderToStaticMarkup(createElement(PopoverContent, { className: classes },
    createElement('div', null, '前提とデータ', createElement('p', null, '最後の出典'))))
  expect(html).toContain('max-h-(--radix-popover-content-available-height)')
  expect(html).toContain('overflow-y-auto')
  expect(html).toContain('overscroll-contain')
  for (const name of width.split(' ')) expect(html).toContain(name)
  if (classes) expect(html).not.toContain('w-72')
  expect(html).toContain('最後の出典')
})
