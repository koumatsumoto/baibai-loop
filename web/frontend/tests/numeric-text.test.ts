import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'

import { NumericText, SvgNumericContent } from '../src/components/NumericText'
import {
  formatComparisonFraction, formatEstimatedAmount, formatModeledProfit, formatHoldingPnlPct,
  formatLocalAmount, formatPct, formatProbability, formatUnitPriceYen, formatYen,
} from '../src/lib/format'

it.each([
  [formatUnitPriceYen(1234.5678), '￥1,234.', '5678', ''],
  [formatLocalAmount('-1234.0560', 'USD'), '-1,234.', '0560', ' USD'],
  [formatLocalAmount('1.123456789012345678', 'JPY'), '1.', '123456789012345678', ' JPY'],
  [formatEstimatedAmount('2164.875', 'USD'), '約2,164.', '88', ' USD'],
  [formatModeledProfit('-0.006', 'USD'), '0.', '01', ' USD未満の損失'],
  [formatComparisonFraction('-0.123'), '-12.', '3', '%'],
  [formatPct(1.2, { sign: true }), '+1.', '2', '%'],
  [formatPct(-0, { sign: true }), '0.', '0', '%'],
  [formatHoldingPnlPct(-0.04), '0.', '0', '%未満'],
  ['-0.2%超', '-0.', '2', '%超'],
  ['0.0 pp未満', '0.', '0', ' pp未満'],
  ['+12.3 bp', '+12.', '3', ' bp'],
  [formatProbability('0.9998'), '99.', '9', '%超'],
  ['20.00円', '20.', '00', '円'],
  ['7.42億円', '7.', '42', '億円'],
])('scales only the already formatted fractional digits in %s', (text, prefix, fraction, suffix) => {
  const html = renderToStaticMarkup(createElement(NumericText, { text, className: 'text-right' }))
  expect(html).toBe(`<span class="type-numeric text-right">${prefix}<span class="numeric-fraction">${fraction}</span>${suffix}</span>`)
  expect(html.replace(/<[^>]+>/g, '')).toBe(text)
  const svg = renderToStaticMarkup(createElement('svg', null,
    createElement('text', null, createElement(SvgNumericContent, { text }))))
  expect(svg).toBe(`<svg><text>${prefix}<tspan class="numeric-fraction">${fraction}</tspan>${suffix}</text></svg>`)
  expect(svg.replace(/<[^>]+>/g, '')).toBe(text)
})

it.each([
  formatYen(1234567), '6.1%\n', '—', '未算出', '2026-12-17', 'TAP.B', '41/2', '1.25%程度を想定', '2.0% ～ 7.5%', '7.42億円から1.23億円',
])('does not split an integer, absence, identifier, date, label, or composite value (%s)', text => {
  const html = renderToStaticMarkup(createElement(NumericText, { text }))
  expect(html).toBe(`<span class="type-numeric">${text}</span>`)
  const svg = renderToStaticMarkup(createElement('svg', null,
    createElement('text', null, createElement(SvgNumericContent, { text }))))
  expect(svg).toBe(`<svg><text>${text}</text></svg>`)
})

it('owns a single fractional size while leaving the font stack and baseline available to the caller', () => {
  const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
  expect(css).toContain("--font-sans: 'Geist Variable', 'Noto Sans JP Variable', sans-serif")
  expect(css).toMatch(/@utility type-numeric\s*\{[^}]*font-variant-numeric:\s*lining-nums tabular-nums;[^}]*letter-spacing:\s*0;/)
  expect(css).toMatch(/@utility numeric-fraction\s*\{\s*font-size:\s*0\.9em;\s*\}/)
})
