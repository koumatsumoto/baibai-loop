import { describe, expect, it } from 'vitest'

import { ApiError, UnpublishedViewError } from '../src/api/client'
import type { WorldView } from '../src/api/types'
import { parseWorldView, worldReadFailure } from '../src/api/world'

const receipt = {
  source_id: 'synthetic-source', request_key: 'current', source_url: 'https://example.org/test',
  body_sha256: 'a'.repeat(64), received_at: '2030-12-31T01:00:00Z',
}
const world = {
  schema_version: 1, generation: 'b'.repeat(64),
  as_of: '2030-12-31', known_at: '2030-12-31T02:00:00Z',
  published_at: '2030-12-31T03:00:00Z',
  common_quarter: '2030-07-01', capital_common_quarter: '2030-04-01',
  areas: [{ area_id: 'JP', name: '日本', kind: 'country' }, { area_id: 'US', name: '米国', kind: 'country' }],
  macro: [{
    area_id: 'JP', metric: 'real_gdp_qoq', period_start: '2030-07-01', period_end: '2030-09-30',
    frequency: 'quarterly', unit: 'percent', value: 0, status: 'observed', definition: '実質・季調', receipt,
  }, {
    area_id: 'US', metric: 'real_gdp_qoq', period_start: '2030-07-01', period_end: '2030-09-30',
    frequency: 'quarterly', unit: 'percent', value: null, status: 'missing', definition: '実質・季調',
  }],
  capital: [{
    area_id: 'JP', period_start: '2030-04-01', period_end: '2030-06-30',
    category: 'direct', currency: 'USD', assets: 10, liabilities: 15, net_inflow: 5,
    definition: '四半期取引額', receipt,
  }],
  policies: [{
    event_id: 'synthetic-policy', area_id: 'US', title: '制度例', status: 'announced',
    published_on: '2030-12-30', effective_from: '2031-01-01', sector: '例', scope: '対象範囲',
    facts: [{ label: '例', value: 12, unit: 'percent', meaning: 'statutory_rate' }], receipt,
  }],
  market_observation: null,
} satisfies WorldView

describe('world fixed read model', () => {
  it('accepts the actual household final-consumption metric only at a quarterly percent coordinate', () => {
    const row = { ...world.macro[0]!, metric: 'real_household_consumption_qoq' as const }
    expect(parseWorldView({ ...world, macro: [row] }).macro[0]?.value).toBe(0)
    expect(() => parseWorldView({ ...world, macro: [{ ...row, frequency: 'monthly', period_end: '2030-07-31' }] })).toThrow()
    expect(() => parseWorldView({ ...world, macro: [{ ...row, unit: 'index' }] })).toThrow()
  })

  it('retains distinct actual zero, unknown, finance transaction quarter and announced policy', () => {
    const model = parseWorldView(world)
    expect(model).toBe(world)
    expect(model.macro.map(row => row.value)).toEqual([0, null])
    expect(model.capital_common_quarter).toBe('2030-04-01')
    expect(model.policies[0]?.status).toBe('announced')
  })

  it('accepts the previous no-trade body and checks actual monthly trade dimensions separately', () => {
    expect(parseWorldView(world).trade).toBeUndefined()
    const trade = {
      reporter_area_id: 'JP', partner_code: 'EU', partner_label: 'EU', partner_kind: 'aggregate',
      direction: 'export', commodity_id: 'passenger_cars', commodity_label: 'Passenger cars',
      period_start: '2030-11-01', period_end: '2030-11-30', published_on: '2030-12-25',
      edition_status: 'detailed', value_basis: 'FOB', value_million_jpy: 123,
      quantity: 0, quantity_unit: 'NO', value_yoy_percent: 5.5, quantity_yoy_percent: null,
      definition: 'Synthetic reported nominal million JPY', receipt,
    } satisfies NonNullable<WorldView['trade']>[number]
    const additional = { ...world, trade: [trade] }
    expect(parseWorldView(additional).trade).toEqual([trade])
    expect(parseWorldView(additional).trade?.[0]?.quantity).toBe(0)
    for (const invalid of [
      { ...trade, reporter_area_id: 'US' }, { ...trade, partner_code: 'EA' }, { ...trade, partner_kind: 'country' },
      { ...trade, value_million_jpy: null }, { ...trade, quantity: null, quantity_yoy_percent: 1 },
      { ...trade, value_yoy_percent: -101 },
      { ...trade, value_basis: 'CIF' }, { ...trade, quantity_unit: null },
      { ...trade, value_million_jpy: -1 }, { ...trade, quantity: 0.5 },
      { ...trade, period_end: '2030-11-29' }, { ...trade, published_on: '2031-01-01' },
      { ...trade, receipt: { ...receipt, received_at: '2031-01-01T00:00:00Z' } },
    ]) {
      expect(() => parseWorldView({ ...world, trade: [invalid] })).toThrow(TypeError)
    }
    expect(() => parseWorldView({ ...world, trade: [trade, trade] })).toThrow(TypeError)
  })

  it('keeps official trade index levels and changes separate from principal commodity amounts', () => {
    expect(parseWorldView(world).trade_indices).toBeUndefined()
    const row = {
      reporter_area_id: 'JP', partner_code: 'WORLD', partner_label: 'WORLD', partner_kind: 'aggregate',
      direction: 'import', period_start: '2030-11-01', period_end: '2030-11-30', published_on: '2030-12-25',
      base_year: 2020, observation_status: 'provisional', value_index: 212.5,
      quantity_index: 102.6, price_index: 207.1, value_yoy_percent: 27.5,
      quantity_yoy_percent: 4.2, price_yoy_percent: 22.3, definition: 'Synthetic index (2020=100)', receipt,
    } satisfies NonNullable<WorldView['trade_indices']>[number]
    const expanded = parseWorldView({ ...world, trade_indices: [row] })
    expect(expanded.trade).toBeUndefined()
    expect(expanded.trade_indices).toEqual([row])
    for (const invalid of [
      { ...row, base_year: 2015 }, { ...row, partner_code: 'EA' }, { ...row, partner_code: 'KR' },
      { ...row, observation_status: 'fixed' }, { ...row, price_index: null },
      { ...row, quantity_yoy_percent: -101 }, { ...row, value_index: -1 },
      { ...row, published_on: '2030-11-29' }, { ...row, published_on: '2031-01-01' },
    ]) expect(() => parseWorldView({ ...world, trade_indices: [invalid] })).toThrow(TypeError)
    expect(() => parseWorldView({ ...world, trade_indices: [row, row] })).toThrow(TypeError)
  })

  it('retains distinct monthly industrial and manufacturing production volume changes', () => {
    const industrial = {
      ...world.macro[0]!, metric: 'industrial_production_yoy', frequency: 'monthly',
      period_start: '2030-11-01', period_end: '2030-11-30', value: 1.2,
      definition: 'BTE industry excluding construction, same-edition t/t−12',
    } as const
    const manufacturing = { ...industrial, metric: 'manufacturing_production_yoy', value: -0.4,
      definition: 'C manufacturing, same-edition t/t−12' } as const
    expect(parseWorldView({ ...world, macro: [industrial, manufacturing] }).macro).toEqual([industrial, manufacturing])
    for (const invalid of [
      { ...industrial, frequency: 'quarterly', period_start: '2030-10-01', period_end: '2030-12-31' },
      { ...manufacturing, unit: 'index' },
      { ...manufacturing, frequency: 'daily', period_end: '2030-11-01' },
    ]) expect(() => parseWorldView({ ...world, macro: [invalid] })).toThrow(TypeError)
  })

  it('retains the reported monthly US TIC measure and signed amount without a BOP conversion', () => {
    expect(parseWorldView(world).tic).toBeUndefined()
    const row = {
      reporter_area_id: 'US', series_id: 'domestic_long_term', source_label: 'Net U.S. sales', source_line: 3,
      measure: 'securities_transaction', sector: 'total', basis: 'foreign_net_us_acquisition',
      period_start: '2030-10-01', period_end: '2030-10-31', published_on: '2030-12-15',
      value_usd_billion: -29.1, definition: 'Synthetic TIC net transactions, not holdings', receipt,
    } satisfies NonNullable<WorldView['tic']>[number]
    expect(parseWorldView({ ...world, tic: [row] }).tic).toEqual([row])
    expect(parseWorldView({ ...world, tic: [{ ...row, value_usd_billion: 0 }] }).tic?.[0]?.value_usd_billion).toBe(0)
    for (const invalid of [
      { ...row, reporter_area_id: 'JP' }, { ...row, value_usd_billion: null },
      { ...row, measure: 'bank_liability_change' }, { ...row, source_line: 3.1 },
      { ...row, period_end: '2030-11-01' }, { ...row, published_on: '2030-10-01' },
    ]) expect(() => parseWorldView({ ...world, tic: [invalid] })).toThrow(TypeError)
    expect(() => parseWorldView({ ...world, tic: [row, row] })).toThrow(TypeError)
  })

  it('rejects invalid source links/clock, fake missing figures and mixed periods', () => {
    const first = world.macro[0]!
    const rest = world.macro.slice(1)
    for (const source_url of ['http://example.org', 'https://user@example.org', 'javascript:alert(1)']) {
      expect(() => parseWorldView({
        ...world, macro: [{ ...first, receipt: { ...receipt, source_url } }, ...rest],
      })).toThrow(TypeError)
    }
    expect(() => parseWorldView({
      ...world, macro: [{ ...first, receipt: { ...receipt, received_at: '2031-01-01T00:00:00Z' } }, ...rest],
    })).toThrow(TypeError)
    expect(() => parseWorldView({
      ...world, macro: [first, { ...rest[0], value: 0 }],
    })).toThrow(TypeError)
    expect(() => parseWorldView({
      ...world, macro: [{ ...first, period_end: '2030-09-01' }, ...rest],
    })).toThrow(TypeError)
    expect(() => parseWorldView({ ...world, macro: [first, first] })).toThrow(TypeError)
  })

  it('distinguishes unpublished and authorization from invalid or failed data', () => {
    expect(worldReadFailure(new UnpublishedViewError(404, 'Not found'))).toBe('unpublished')
    expect(worldReadFailure(new ApiError(401, 'Unauthorized'))).toBe('unauthorized')
    expect(worldReadFailure(new ApiError(404, 'not a world missing view'))).toBe('error')
    expect(worldReadFailure(new TypeError())).toBe('error')
  })
})
