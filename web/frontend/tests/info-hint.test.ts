import { createElement, type ComponentProps, type MouseEvent, type PointerEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

import { InfoHint } from '../src/components/InfoHint'

const captureTrigger = vi.hoisted(() => vi.fn())

vi.mock('../src/components/ui/popover', async original => {
  const real = await original<typeof import('../src/components/ui/popover')>()
  return {
    ...real,
    PopoverTrigger: (props: ComponentProps<typeof real.PopoverTrigger>) => {
      captureTrigger(props)
      return createElement(real.PopoverTrigger, props)
    },
  }
})

const reportHint: ComponentProps<typeof InfoHint> = {
  label: 'モデルの強さと信頼度',
  children: '信頼度は勝率ではありません。',
}

describe('report information controls', () => {
  it.each([
    { pointerType: 'mouse', detail: 1 },
    { pointerType: 'touch', detail: 1 },
    { pointerType: 'keyboard', detail: 0 },
  ])('lets the native popover handle $pointerType activation, even after dismissal', ({ pointerType, detail }) => {
    captureTrigger.mockClear()
    const html = renderToStaticMarkup(createElement(InfoHint, reportHint))
    expect(html).toMatch(/<button[^>]+aria-label="モデルの強さと信頼度の説明"/)
    expect(html).toContain('aria-expanded="false"')
    expect(html).toContain('type="button"')
    expect(html).toMatch(/<svg\b(?=[^>]*aria-hidden="true")(?=[^>]*class="[^"]*\bsize-4\b)[^>]*>/)
    expect(captureTrigger.mock.calls[0][0].className).toContain('size-11')
    const props = captureTrigger.mock.calls[0][0] as ComponentProps<'button'>
    const preventDefault = vi.fn()
    // A pointer can still be on the button when the native popover closes on Escape.
    if (detail !== 0) props.onPointerEnter?.({ pointerType } as PointerEvent<HTMLButtonElement>)
    props.onClick?.({ detail, preventDefault } as unknown as MouseEvent<HTMLButtonElement>)
    expect(preventDefault).not.toHaveBeenCalled()
    expect(props.onPointerEnter).toBeUndefined()
    expect(props.onPointerLeave).toBeUndefined()
  })
})
