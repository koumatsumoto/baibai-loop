import { createElement, type PropsWithChildren } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

import AllocationChart from '../src/components/AllocationChart'

const { pieProps, chartProps } = vi.hoisted(() => ({ pieProps: vi.fn(), chartProps: vi.fn() }))

// Capture the chart configuration without a browser layout or mutating the financial inputs.
vi.mock('recharts', () => ({
  Pie: (props: object) => {
    pieProps(props)
    return null
  },
  PieChart: ({ children, ...props }: PropsWithChildren) => {
    chartProps(props)
    return children
  },
  Tooltip: () => null,
}))

describe('Asset allocation chart', () => {
  it.each([
    { values: [640, 355, 5], label: 'three slices with a small reservation' },
    { values: [0, 1_000, 0], label: 'cash only' },
  ])('keeps the chart size, accessible name and actual series for $label', ({ values }) => {
    const allocation = [
      { key: 'holdings', value: values[0]!, fill: 'var(--chart-1)' },
      { key: 'available', value: values[1]!, fill: 'var(--chart-2)' },
      { key: 'reserved', value: values[2]!, fill: 'var(--chart-3)' },
    ]

    renderToStaticMarkup(createElement(AllocationChart, { allocation }))

    expect(chartProps).toHaveBeenLastCalledWith({
      accessibilityLayer: true,
      'aria-label': '資産配分',
      width: 220,
      height: 220,
    })
    expect(pieProps).toHaveBeenLastCalledWith(expect.objectContaining({
      data: allocation,
      dataKey: 'value',
      nameKey: 'key',
      rootTabIndex: -1,
      startAngle: 90,
      endAngle: -270,
      innerRadius: 74,
      outerRadius: 100,
      stroke: 'var(--chart-edge)',
      strokeWidth: 1,
      isAnimationActive: false,
    }))
    // Small slices must retain their true angle, not a visual minimum.
    expect(pieProps.mock.lastCall?.[0]).not.toHaveProperty('minAngle')
    expect(pieProps.mock.lastCall?.[0]).not.toHaveProperty('paddingAngle')
  })
})
