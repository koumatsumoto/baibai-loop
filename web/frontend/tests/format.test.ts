import { describe, expect, it } from 'vitest'

import {
  EMPTY,
  formatJstDateTime,
  formatPct,
  formatProbability,
  formatUnitPriceYen,
  formatComparisonFraction,
  formatValueDiscount,
  formatYen,
} from '../src/lib/format'

describe('formatJstDateTime', () => {
  it('renders a +09:00 stamp as JST wall-clock YYYY-MM-DD HH:mm', () => {
    expect(formatJstDateTime('2026-07-19T12:00:00+09:00')).toBe('2026-07-19 12:00')
  })

  it('converts a UTC instant to JST (+9h)', () => {
    expect(formatJstDateTime('2026-07-19T03:00:00Z')).toBe('2026-07-19 12:00')
  })

  it('reads an offset-less stamp as JST rather than the viewer timezone', () => {
    expect(formatJstDateTime('2026-07-19T12:00:00')).toBe('2026-07-19 12:00')
  })

  it('does not invent an execution time for a date-only record', () => {
    expect(formatJstDateTime('2026-07-19')).toBe('2026-07-19')
  })

  it('keeps the same instant across a non-JST offset', () => {
    expect(formatJstDateTime('2026-07-18T23:00:00-04:00')).toBe('2026-07-19 12:00')
  })
})

describe('formatYen', () => {
  it('formats whole yen with the ¥ symbol and grouping', () => {
    expect(formatYen(1234567)).toBe('￥1,234,567')
  })

  it('rounds to whole yen', () => {
    expect(formatYen(1234.6)).toBe('￥1,235')
  })
})

describe('formatComparisonFraction', () => {
  it.each([
    ['0', '0%'], ['-0', '0%'], ['0.00000049', '0%超'], ['-0.00000049', '0%未満'],
    ['0.0000005', '0.0001%'], ['-0.0000005', '-0.0001%'], ['0.008', '0.8%'],
  ])('retains the sign at the displayed precision (%s)', (fraction, expected) => {
    expect(formatComparisonFraction(fraction)).toBe(expected)
  })
})

describe('formatValueDiscount', () => {
  it.each([
    ['0.2', '20.0%'], ['0.008', '0.8%'], ['0.242593231', '24.3%'], ['-19.62195122', '-1,962.2%'],
    ['0', '0.0%'], ['-0.000', '0.0%'],
    ['0.00049', '0%超'], ['-0.00049', '0%未満'],
    ['0.0005', '0.1%'], ['-0.0005', '-0.1%'],
  ])('shows one decimal and preserves the side of a rounded zero (%s)', (fraction, expected) => {
    expect(formatValueDiscount(fraction)).toBe(expected)
  })
})

describe('formatProbability', () => {
  it.each([
    ['0', '0%'], ['-0.000', '0%'], ['1', '100%'], ['1.000', '100%'],
    ['0.00000049', '0.0001%未満'], ['0.99999951', '99.9999%超'],
    ['0.000000000000000001', '0.0001%未満'], ['0.999999999999999999', '99.9999%超'],
    ['0.000001', '0.0001%'], ['0.999999', '99.9999%'], ['0.004', '0.4%'], ['0.996', '99.6%'],
  ])('distinguishes a rounded endpoint from exact 0 or 1 (%s)', (fraction, expected) => {
    expect(formatProbability(fraction)).toBe(expected)
  })
})

describe('formatPct', () => {
  it('formats a raw percentage to one decimal', () => {
    expect(formatPct(12.34)).toBe('12.3%')
  })

  it('adds a leading + only for positive values when signed', () => {
    expect(formatPct(1.2, { sign: true })).toBe('+1.2%')
    expect(formatPct(-1.2, { sign: true })).toBe('-1.2%')
    expect(formatPct(0, { sign: true })).toBe('0.0%')
  })

  it('keeps equal opening and ending values flat after compounding', () => {
    for (const high of [109, 114]) {
      const pct = ((high / 100) * (100 / high) - 1) * 100
      expect(formatPct(pct, { sign: true })).toBe('0.0%')
    }
  })

  it('honours a custom digit count', () => {
    expect(formatPct(1.239, { digits: 2 })).toBe('1.24%')
  })
})

describe('EMPTY', () => {
  it('is the em dash placeholder', () => {
    expect(EMPTY).toBe('—')
  })
})


describe('unit prices', () => {
  it('keeps per-share fractions without changing whole-yen totals', () => {
    expect(formatUnitPriceYen(1052.5)).toBe('￥1,052.5')
    expect(formatUnitPriceYen(1052.1234)).toBe('￥1,052.1234')
    expect(formatUnitPriceYen(1052)).toBe('￥1,052')
    expect(formatYen(1052.5)).toBe('￥1,053')
  })

})
