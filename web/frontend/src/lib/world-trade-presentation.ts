import type { WorldTradeIndex, WorldTradeObservation } from '../api/types'

type Partner = WorldTradeObservation['partner_code']
export type TradeDirection = WorldTradeObservation['direction']

export const TRADE_PARTNERS = {
  WORLD: '世界計', US: '米国', CN: '中国', KR: '韓国', EU: 'EU（集計）',
  ASIA: 'アジア（集計）', ASEAN: 'ASEAN（集計）', MIDDLE_EAST: '中東（集計）',
} as const satisfies Record<Partner, string>

const COMMODITIES: Readonly<Record<string, string>> = {
  total: '貿易総額', motor_vehicles: '自動車', passenger_cars: '乗用車', motor_vehicle_parts: '自動車の部分品',
  semiconductor_machinery: '半導体等製造装置', medical_products: '医薬品', iron_and_steel_products: '鉄鋼製品',
  crude_petroleum: '石油', lng: '液化天然ガス（LNG）', lpg: '液化石油ガス（LPG）',
}

export function tradeCommodityLabel(row: WorldTradeObservation) {
  return COMMODITIES[row.commodity_id] ?? row.commodity_label
}

export function tradeQuantityUnit(row: WorldTradeObservation) {
  if (row.quantity_unit === 'NO' && ['motor_vehicles', 'passenger_cars'].includes(row.commodity_id)) return '台'
  const labels: Readonly<Record<string, string>> = { MT: 't', TMT: '千t', TKL: '千kL', KG: 'kg' }
  return row.quantity_unit === null ? null : labels[row.quantity_unit] ?? row.quantity_unit
}

/** Select the same retained month; never substitute an aggregate, an older month or a foreign reporter. */
export function tradeScope(rows: readonly WorldTradeObservation[], areaId: string, requestedPartner: Partner, direction: TradeDirection) {
  const month = rows.map(row => row.period_start).sort().at(-1)
  if (month === undefined) return null
  const current = rows.filter(row => row.period_start === month)
  const partners = (Object.keys(TRADE_PARTNERS) as Partner[]).filter(partner => current.some(row => row.partner_code === partner))
  const partner = areaId === 'JP' ? partners.includes(requestedPartner) ? requestedPartner : partners[0]
    : current.find(row => row.partner_kind === 'country' && row.partner_code === areaId)?.partner_code
  if (partner === undefined) return null
  const sameDirection = current.filter(row => row.direction === direction)
  const selected = sameDirection.filter(row => row.partner_code === partner)
  // A shared visual scale for the same direction, all retained partner scopes. No sums of their overlapping amounts.
  const magnitudes = sameDirection.filter(row => row.commodity_id !== 'total')
    .flatMap(row => [row.value_yoy_percent, row.quantity_yoy_percent])
    .flatMap(value => value === null ? [] : [Math.abs(value)])
  const extent = Math.max(10, Math.ceil(Math.max(0, ...magnitudes) / 10) * 10)
  const order = Object.keys(COMMODITIES)
  const rank = (row: WorldTradeObservation) => { const index = order.indexOf(row.commodity_id); return index < 0 ? order.length : index }
  return { month, partner, partners, selected: selected.sort((a, b) => rank(a) - rank(b)), extent }
}

export function tradeMonthOrdinal(period: string) {
  return Number(period.slice(0, 4)) * 12 + Number(period.slice(5, 7)) - 1
}

/** Official index series only: the latest common period, one received edition, and original 2020 base. */
export function tradeIndexScope(rows: readonly WorldTradeIndex[], partner: Partner, direction: TradeDirection) {
  const month = rows.map(row => row.period_start).sort().at(-1)
  const latest = rows.find(row => row.period_start === month && row.partner_code === partner && row.direction === direction)
  if (!latest) return null
  const end = tradeMonthOrdinal(latest.period_start)
  const start = end - 11
  const receipt = latest.receipt
  const sameEdition = rows.filter(row => row.direction === direction && row.base_year === latest.base_year
    && row.published_on === latest.published_on && row.receipt.source_id === receipt.source_id
    && row.receipt.request_key === receipt.request_key && row.receipt.source_url === receipt.source_url
    && row.receipt.body_sha256 === receipt.body_sha256
    && row.receipt.received_at === receipt.received_at && (row.receipt.released_at ?? null) === (receipt.released_at ?? null)
    && (row.receipt.edition ?? null) === (receipt.edition ?? null)
    && tradeMonthOrdinal(row.period_start) >= start && tradeMonthOrdinal(row.period_start) <= end)
  const points = sameEdition.filter(row => row.partner_code === partner).sort((a, b) => a.period_start.localeCompare(b.period_start))
  // Keep the 2020 reference and one index scale for the same direction across every retained scope.
  const values = sameEdition.flatMap(row => [row.value_index, row.quantity_index, row.price_index]).flatMap(value => value === null ? [] : [value])
  const minimum = Math.min(100, ...values)
  const maximum = Math.max(100, ...values)
  const target = Math.max(10, (maximum - minimum) / 4)
  const power = 10 ** Math.floor(Math.log10(target))
  const step = ([1, 2, 5, 10].find(factor => factor * power >= target) ?? 10) * power
  const low = Math.floor(minimum / step) * step
  const high = Math.max(low + step, Math.ceil(maximum / step) * step)
  return { latest, points, start, end, low, high }
}
