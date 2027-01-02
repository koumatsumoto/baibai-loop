import type { WorldView } from '../api/types'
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
