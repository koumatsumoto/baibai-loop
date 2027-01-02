import type { WorldTradeObservation } from '../api/types'

type Partner = WorldTradeObservation['partner_code']
export type TradeDirection = WorldTradeObservation['direction']

export const TRADE_PARTNERS = {
  WORLD: '世界計', US: '米国', CN: '中国', KR: '韓国', EU: 'EU（集計）',
  ASIA: 'アジア（集計）', ASEAN: 'ASEAN（集計）', MIDDLE_EAST: '中東（集計）',
} as const satisfies Record<Partner, string>

const COMMODITIES: Readonly<Record<string, string>> = {
  total: '貿易総額', motor_vehicles: '自動車', passenger_cars: '乗用車', motor_vehicle_parts: '自動車の部分品',
  semiconductor_machinery: '半導体等製造装置', medical_products: '医薬品',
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
