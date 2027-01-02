import { describe, expect, it } from 'vitest'

import {
  EMPTY,
  formatGroupedDecimal,
  formatLocalAmount,
  formatJstDateTime,
  formatPct,
  formatProbability,
  formatUnitPriceYen,
  formatComparisonFraction,
  formatHoldingPnlPct,
  formatSignedChange,
  formatYen,
} from '../src/lib/format'

describe('formatJstDateTime', () => {
  it('renders a +09:00 stamp as JST wall-clock YYYY-MM-DD HH:mm', () => {
    expect(formatJstDateTime('2026-07-19T12:00:00+09:00')).toBe('2026-07-19 12:00')
  })

  it('converts a UTC instant to JST (+9h)', () => {
    expect(formatJstDateTime('2026-07-19T03:00:00Z')).toBe('2026-07-19 12:00')
  })

  it.each(['2026-07-19T12:00:00', '2026-07-19T12:00:00+0900', '2026-02-30'])('does not manufacture a time for an invalid wire value (%s)', value => {
    expect(formatJstDateTime(value)).toBe(EMPTY)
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

it('groups recorded decimal strings without coercion, rounding, or trimming trailing zeros', () => {
  const recorded = '-12345678901234567890.0000123400'
  const grouped = '-12,345,678,901,234,567,890.0000123400'
  expect(formatGroupedDecimal(recorded)).toBe(grouped)
  expect(formatLocalAmount(recorded, 'JPY')).toBe(grouped + ' JPY')
  expect(formatLocalAmount(recorded, 'USD')).toBe(grouped + ' USD')
})

describe('formatComparisonFraction', () => {
  it.each([
    ['0', '0.0%'], ['-0.000', '0.0%'],
    ['0.00000049', '0.0%超'], ['-0.00000049', '0.0%未満'],
    ['0.0004999999999999999999', '0.0%超'], ['-0.0004999999999999999999', '0.0%未満'],
    ['0.0005', '0.1%'], ['-0.0005', '-0.1%'], ['0.008', '0.8%'],
    ['0.2', '20.0%'], ['0.242593231', '24.3%'], ['-19.62195122', '-1,962.2%'],
  ])('shows one decimal without confusing a rounded zero for parity (%s)', (fraction, expected) => {
    expect(formatComparisonFraction(fraction)).toBe(expected)
  })
})

describe('formatProbability', () => {
  it.each([
    ['0', '0.0%'], ['-0.000', '0.0%'], ['1', '100.0%'], ['1.000', '100.0%'],
    ['0.00000049', '0.1%未満'], ['0.99999951', '99.9%超'],
    ['0.000000000000000001', '0.1%未満'], ['0.999999999999999999', '99.9%超'],
    ['0.0005', '0.1%'], ['0.9994999999999999999999', '99.9%'], ['0.9995', '99.9%超'],
    ['0.004', '0.4%'], ['0.996', '99.6%'],
  ])('distinguishes a rounded endpoint from exact 0 or 1 (%s)', (fraction, expected) => {
    expect(formatProbability(fraction)).toBe(expected)
  })
})

describe('formatPct', () => {
  it('formats a raw percentage to one decimal', () => {
    expect(formatPct(12.34)).toBe('12.3%')
    expect(formatPct(0.35)).toBe('0.4%')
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
})

describe('formatHoldingPnlPct', () => {
  it.each([
    [0.025, '0.0%超'], [-0.025, '0.0%未満'], [0, '0.0%'],
    [0.05, '+0.1%'], [-0.05, '-0.1%'],
  ])('keeps the direction without increasing the precision (%s)', (value, expected) => {
    expect(formatHoldingPnlPct(value)).toBe(expected)
  })
})

describe('formatSignedChange', () => {
  it.each([
    [-0.036191577999999947, 'pp', '0.0 pp未満'], [0.036, 'pp', '0.0 pp超'], [0, 'pp', '0.0 pp'],
    [-0.028519924, '%', '0.0%未満'], [0.009304184, '%', '0.0%超'], [-0, '%', '0.0%'],
    [-1.25, 'bp', '-1.3 bp'], [0.01, 'bp', '0.0 bp超'], [1_000.5, 'bp', '+1,000.5 bp'],
  ] as const)('preserves a real signed change at one decimal (%s %s)', (value, unit, expected) => {
    expect(formatSignedChange(value, unit)).toBe(expected)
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
