import type { WorldTicObservation, WorldView } from '../api/types'
import { formatPct, formatSignedChange } from './format'

type Observation = WorldView['macro'][number]
export type GrowthMetric = 'real_gdp_qoq' | 'real_gdp_yoy'

export const GROWTH = {
  real_gdp_qoq: { label: '前期比', low: -1, near: .2, high: 1 },
  real_gdp_yoy: { label: '前年同期比', low: -2, near: .5, high: 2 },
} as const

export function quarterLabel(value: string) {
  return value.slice(0, 4) + '年 Q' + (Math.floor((Number(value.slice(5, 7)) - 1) / 3) + 1)
}

export function growthObservation(view: WorldView, areaId: string, metric: GrowthMetric) {
  return view.macro.find(row => row.area_id === areaId && row.metric === metric
    && row.period_start === view.common_quarter && row.frequency === 'quarterly')
}

export function knownValue(row: Observation | undefined): number | null {
  return row?.status === 'observed' ? row.value : null
}

type Band = 'low' | 'negative' | 'neutral' | 'positive' | 'high' | 'missing'

export function growthBand(value: number | null, metric: GrowthMetric): Band {
  if (value === null) return 'missing'
  const { low, near, high } = GROWTH[metric]
  if (value <= low) return 'low'
  if (value <= -near) return 'negative'
  if (value < near) return 'neutral'
  if (value < high) return 'positive'
  return 'high'
}

/** 数字は小数1桁のまま、丸めで地図の凡例境界を誤認させない。色は元の値で決める。 */
export function growthRateLabel(value: number, metric: GrowthMetric): string {
  const text = formatSignedChange(value)
  const { low, near, high } = GROWTH[metric]
  const boundary = [low, -near, near, high].find(point => text === formatPct(point, { sign: true }))
  if (boundary !== undefined && growthBand(value, metric) !== growthBand(boundary, metric)) {
    return text + (value > boundary ? '超' : '未満')
  }
  return text
}

export const PRODUCTION_METRICS = ['industrial_production_yoy', 'manufacturing_production_yoy'] as const
type ProductionMetric = typeof PRODUCTION_METRICS[number]
type ProductionPair = Partial<Record<ProductionMetric, Observation>>

/** Four paired areas establish a comparative display, not an observation or investment eligibility gate. */
export function industrialProductionComparison(view: WorldView, areaId: string) {
  const observations = view.macro.filter(row => PRODUCTION_METRICS.some(metric => metric === row.metric))
  if (observations.length === 0) return null

  const rowsFor = (month: string) => view.areas.map(area => ({
    area,
    pair: Object.fromEntries(PRODUCTION_METRICS.map(metric => [
      metric, observations.find(row => row.area_id === area.area_id && row.metric === metric && row.period_start === month),
    ])) as ProductionPair,
  }))
  const months = [...new Set(observations.map(row => row.period_start))].sort().reverse()
  const month = months.find(date => rowsFor(date).filter(({ pair }) =>
    PRODUCTION_METRICS.every(metric => knownValue(pair[metric]) !== null)).length >= 4)
  const rows = month ? rowsFor(month) : []
  const selected = rows.find(row => row.area.area_id === areaId)?.pair ?? {}
  const counts = PRODUCTION_METRICS.map(metric => rows.filter(({ pair }) => knownValue(pair[metric]) !== null).length)
  const extent = Math.max(1, Math.ceil(Math.max(0, ...rows.flatMap(({ pair }) =>
    PRODUCTION_METRICS.map(metric => Math.abs(knownValue(pair[metric]) ?? 0))))))
  const latest = PRODUCTION_METRICS.flatMap(metric => {
    const row = observations.filter(row => row.area_id === areaId && row.metric === metric)
      .sort((left, right) => right.period_start.localeCompare(left.period_start))[0]
    return row && (!month || row.period_start > month) ? [row] : []
  })
  return { month, rows, selected, counts, extent, latest }
}

/** The OECD definition preserves the source status for both levels of the YoY calculation. */
export function provisionalProduction(row: Observation | undefined) {
  return row?.receipt?.source_id === 'world_oecd_industrial_production' && row.definition.includes('(status P)')
}


/** Use the latest month with at least four actual areas only for the visual comparison. */
export function retailVolumeComparison(view: WorldView, areaId: string) {
  const observations = view.macro.filter(row => row.metric === 'retail_trade_volume_yoy')
  if (observations.length === 0) return null
  const rowsFor = (month: string) => view.areas.map(area => ({
    area,
    row: observations.find(row => row.area_id === area.area_id && row.period_start === month),
  }))
  const months = [...new Set(observations.map(row => row.period_start))].sort().reverse()
  const month = months.find(date => rowsFor(date).filter(({ row }) => knownValue(row) !== null).length >= 4)
  const rows = month ? rowsFor(month) : []
  const selected = rows.find(row => row.area.area_id === areaId)?.row
  const count = rows.filter(({ row }) => knownValue(row) !== null).length
  const extent = Math.max(1, Math.ceil(Math.max(0, ...rows.map(({ row }) => Math.abs(knownValue(row) ?? 0)))))
  const local = observations.filter(row => row.area_id === areaId).sort((a, b) => b.period_start.localeCompare(a.period_start))
  const latest = local[0]
  const other = latest && latest.period_start !== month && (!month || latest.period_start > month || knownValue(selected) === null) ? latest : undefined
  const comparable = local.find(row => knownValue(row) !== null)
  // A last observed rate is separately dated, never inserted into the common month.
  const last = comparable && comparable.period_start !== selected?.period_start && comparable.period_start !== other?.period_start
    && (knownValue(selected) === null || (other && knownValue(other) === null)) ? comparable : undefined
  return { month, rows, selected, count, extent, other, last }
}

/** Preserve the OECD source's explicit missing/estimated/provisional operand distinctions. */
export function retailObservationNote(row: Observation | undefined) {
  if (row?.receipt?.source_id !== 'world_oecd_retail_volume') return null
  if (row.status === 'missing') {
    if (row.definition.includes('sender-estimated level excluded')) return '推計値のため比較なし'
    if (row.definition.includes('prior-year month unreturned')) return '前年同月値なし'
  }
  return knownValue(row) !== null && row.definition.includes('(status P)') ? '暫定値を含む' : null
}

export const REAL_TRADE_METRICS = [
  ['real_exports_qoq', 'real_imports_qoq'], ['real_exports_yoy', 'real_imports_yoy'],
] as const
type RealTradeMetric = typeof REAL_TRADE_METRICS[number][number]
type RealTradePair = Partial<Record<RealTradeMetric, Observation>>

/** Compare the exact World GDP quarter. Absent trade data never borrows another quarter. */
export function realTradeComparison(view: WorldView, areaId: string) {
  const metrics = REAL_TRADE_METRICS.flat()
  const observations = view.macro.filter(row => metrics.some(metric => metric === row.metric))
  if (observations.length === 0) return null
  const rows = view.areas.map(area => ({
    area,
    pair: Object.fromEntries(metrics.map(metric => [
      metric, observations.find(row => row.area_id === area.area_id && row.metric === metric && row.period_start === view.common_quarter),
    ])) as RealTradePair,
  }))
  const count = rows.filter(({ pair }) => metrics.every(metric => knownValue(pair[metric]) !== null)).length
  const extent = REAL_TRADE_METRICS.map(group => Math.max(1, Math.ceil(Math.max(0,
    ...rows.flatMap(({ pair }) => group.map(metric => Math.abs(knownValue(pair[metric]) ?? 0)))))))
  const hasActual = rows.some(({ pair }) => metrics.some(metric => knownValue(pair[metric]) !== null))
  const selected = rows.find(row => row.area.area_id === areaId)?.pair ?? {}
  return { quarter: view.common_quarter, rows, selected, count, extent, hasActual }
}

export function provisionalTradeVolume(row: Observation | undefined) {
  return row?.receipt?.source_id === 'world_oecd_g20_trade_volume' && row.definition.includes('source observation status P')
}

export const HOUSEHOLD_CONSUMPTION_METRICS = ['real_household_consumption_qoq', 'real_household_consumption_yoy'] as const
type HouseholdConsumptionMetric = typeof HOUSEHOLD_CONSUMPTION_METRICS[number]

/** Compare household and NPISH final consumption on the exact GDP quarter, never an older observation. */
export function householdConsumptionComparison(view: WorldView, areaId: string) {
  const observations = view.macro.filter(row => HOUSEHOLD_CONSUMPTION_METRICS.some(metric => metric === row.metric))
  if (!observations.length) return null
  const rows = view.areas.map(area => ({
    area,
    pair: Object.fromEntries(HOUSEHOLD_CONSUMPTION_METRICS.map(metric => [
      metric, observations.find(row => row.area_id === area.area_id && row.metric === metric && row.period_start === view.common_quarter),
    ])) as Partial<Record<HouseholdConsumptionMetric, Observation>>,
  }))
  const count = rows.filter(({ pair }) => HOUSEHOLD_CONSUMPTION_METRICS.every(metric => knownValue(pair[metric]) !== null)).length
  const selected = rows.find(row => row.area.area_id === areaId)?.pair ?? {}
  return { quarter: view.common_quarter, rows, selected, count }
}

export function householdConsumptionNote(row: Observation | undefined) {
  if (row?.receipt?.source_id !== 'world_oecd_g20_household_consumption') return null
  if (row.status === 'missing' && row.definition.includes('source-estimated value excluded')) return '推計値のため比較なし'
  return knownValue(row) !== null && row.definition.includes('source observation status P') ? '暫定値を含む' : null
}

export const HISTORY_METRICS = [
  ['GDP', ['real_gdp_qoq', 'real_gdp_yoy']],
  ['実質民間消費', HOUSEHOLD_CONSUMPTION_METRICS],
  ['輸出入', ['real_exports_qoq', 'real_exports_yoy', 'real_imports_qoq', 'real_imports_yoy']],
  ['生産・小売', ['industrial_production_yoy', 'manufacturing_production_yoy', 'retail_trade_volume_yoy']],
  ['物価', ['headline_cpi_yoy']],
] as const
export type HistoryMetric = typeof HISTORY_METRICS[number][1][number]

const monthIndex = (date: string) => Number(date.slice(0, 4)) * 12 + Number(date.slice(5, 7)) - 1
const periodDate = (index: number) => Math.floor(index / 12) + '-' + String(index % 12 + 1).padStart(2, '0') + '-01'

function sameHistoryReceipt(source: Observation['receipt'] | undefined, receipt: Observation['receipt'] | undefined) {
  return source != null && receipt != null && source.source_id === receipt.source_id && source.request_key === receipt.request_key
    && source.source_url === receipt.source_url && source.body_sha256 === receipt.body_sha256
    && source.received_at === receipt.received_at && source.released_at === receipt.released_at
    && source.edition === receipt.edition
}

/** A history uses one actual source edition and calendar. Row definitions may carry period-specific operands/status. */
export function macroHistory(view: WorldView, areaId: string, metric: HistoryMetric) {
  const quarterly = metric.startsWith('real_')
  const rows = view.macro.filter(row => row.area_id === areaId && row.metric === metric
    && row.unit === 'percent' && row.frequency === (quarterly ? 'quarterly' : 'monthly'))
    .sort((a, b) => a.period_start.localeCompare(b.period_start))
  const latest = rows.at(-1)
  if (!latest) return null
  const anchor = rows.findLast(row => row.receipt)
  const receipt = anchor?.receipt
  const sameEdition = rows.filter(row => {
    const source = row.receipt
    if (!source) return knownValue(row) === null
    return sameHistoryReceipt(source, receipt)
  })
  const byPeriod = new Map(sameEdition.map(row => [row.period_start, row]))
  const first = monthIndex(sameEdition[0]?.period_start ?? latest.period_start)
  const last = monthIndex(latest.period_start)
  const step = quarterly ? 3 : 1
  const points = Array.from({ length: Math.floor((last - first) / step) + 1 }, (_, index) => {
    const period = periodDate(first + index * step)
    const row = byPeriod.get(period)
    return { period, row, value: knownValue(row) }
  })
  const count = points.filter(point => point.value !== null).length
  return { quarterly, points, count, anchor }
}

/** Offer only comparable trends in the same retained edition. Align to the selected area's calendar, not row position. */
export function comparableMacroHistories(view: WorldView, areaId: string, metric: HistoryMetric, primary: ReturnType<typeof macroHistory>) {
  const receipt = primary?.anchor?.receipt
  if (!primary || !receipt || primary.count < 2) return []
  const actualDays = new Set(primary.points.filter(point => point.value !== null).map(point => point.period))
  const candidates = new Set(view.macro.filter(row => row.metric === metric && actualDays.has(row.period_start)
    && knownValue(row) !== null && sameHistoryReceipt(row.receipt, receipt)).map(row => row.area_id))
  return view.areas.flatMap(area => {
    if (area.area_id === areaId || !candidates.has(area.area_id)) return []
    const history = macroHistory(view, area.area_id, metric)
    if (!history || !sameHistoryReceipt(history.anchor?.receipt, receipt)) return []
    const byPeriod = new Map(history.points.map(point => [point.period, point]))
    const points = primary.points.map(({ period }) => byPeriod.get(period) ?? { period, row: undefined, value: null })
    const observed = points.filter(point => point.value !== null)
    if (observed.filter(point => actualDays.has(point.period)).length < 2) return []
    return [{ area, points, count: observed.length, anchor: points.findLast(point => point.row?.receipt)?.row }]
  })
}

export type CapitalHistoryCategory = WorldView['capital'][number]['category']

/** Quarterly transactions in one retained edition, currency and category; inconsistent source net is never an observation. */
export function capitalHistory(view: WorldView, areaId: string, category: CapitalHistoryCategory) {
  const rows = view.capital.filter(row => row.area_id === areaId && row.category === category)
    .sort((a, b) => a.period_start.localeCompare(b.period_start))
  const anchor = rows.at(-1)
  if (!anchor) return null
  const sameEdition = rows.filter(row => row.currency === anchor.currency && sameHistoryReceipt(row.receipt, anchor.receipt))
  const byPeriod = new Map(sameEdition.map(row => [row.period_start, row]))
  const first = monthIndex(sameEdition[0]!.period_start)
  const last = monthIndex(anchor.period_start)
  const points = Array.from({ length: Math.floor((last - first) / 3) + 1 }, (_, index) => {
    const period = periodDate(first + index * 3)
    const row = byPeriod.get(period)
    return { period, row, value: row?.net_reconciliation === 'inconsistent_reported_net' ? null : row?.net_inflow ?? null }
  })
  return {
    anchor, points, count: points.filter(point => point.value !== null).length,
    inconsistent: points.filter(point => point.row?.net_reconciliation === 'inconsistent_reported_net').length,
  }
}

export const TIC_MAIN_SERIES = [
  ['monthly_portfolio_inflows', 'TIC総計（混合）'],
  ['net_long_term_transactions', '長期証券取引の純額'],
  ['domestic_long_term', '外国による米国長期証券の純取得'],
  ['foreign_long_term', '米国による外国長期証券の純売却'],
  ['short_term_custody', '外国保有の米国短期証券・預り負債増減'],
  ['banks_net_dollar_liabilities', '銀行自身の純ドル負債増減'],
] as const

/** Keep all plotted months in one received TIC release; never join vintages. */
export function ticComparison(rows: readonly WorldTicObservation[]) {
  const anchor = [...rows].sort((a, b) => b.published_on.localeCompare(a.published_on)
    || Date.parse(b.receipt.received_at) - Date.parse(a.receipt.received_at))[0]
  if (!anchor) return null
  const receipt = anchor.receipt
  const sameEdition = rows.filter(row => row.published_on === anchor.published_on
    && row.receipt.source_id === receipt.source_id && row.receipt.request_key === receipt.request_key
    && row.receipt.source_url === receipt.source_url && row.receipt.body_sha256 === receipt.body_sha256
    && row.receipt.received_at === receipt.received_at && row.receipt.released_at === receipt.released_at
    && row.receipt.edition === receipt.edition)
  const months = [...new Set(sameEdition.map(row => row.period_start))].sort()
  const points = (id: string) => months.map(month => sameEdition.find(row => row.series_id === id && row.period_start === month))
  const primary = TIC_MAIN_SERIES.map(([id, label]) => ({ id, label, points: points(id) }))
  const extent = Math.max(1, Math.ceil(Math.max(0, ...primary.flatMap(series =>
    series.points.map(row => Math.abs(row?.value_usd_billion ?? 0)))) / 10) * 10)
  const original = [...new Map(sameEdition.map(row => [row.series_id, row])).values()]
    .sort((a, b) => a.source_line - b.source_line).map(row => ({ row, points: points(row.series_id) }))
  return { anchor, months, primary, extent, original }
}
