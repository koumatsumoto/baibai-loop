// Saved timestamps use their own offsets; display is anchored to Asia/Tokyo.

export const EMPTY = '—'

const JST = 'Asia/Tokyo'

const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/

export function isCalendarDay(value: unknown): value is string {
  if (typeof value !== 'string' || !DATE_ONLY.test(value)) return false
  const time = Date.parse(value)
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 10) === value
}

export function isZonedTimestamp(value: unknown): value is string {
  return typeof value === 'string' && isCalendarDay(value.slice(0, 10))
    && /^T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value.slice(10)) && Number.isFinite(Date.parse(value))
}

// 比較に必要な場合だけ暦日を日本時間の午前0時とする。
export function toInstant(value: string): Date {
  if (DATE_ONLY.test(value)) return new Date(`${value}T00:00:00+09:00`)
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value)
  return new Date(hasZone ? value : `${value}+09:00`)
}

const jstClock = new Intl.DateTimeFormat('en-US', {
  timeZone: JST,
  hourCycle: 'h23',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
})

/** 日付は市場の暦日をそのまま示し、時刻だけを日本時間に直す。 */
export function formatJstDateTime(value: string): string {
  if (DATE_ONLY.test(value)) return value
  const parts = jstClock.formatToParts(toInstant(value))
  const get = (type: string) => parts.find((part) => part.type === type)?.value ?? ''
  return `${get('year')}-${get('month')}-${get('day')} ${get('hour')}:${get('minute')}`
}

const yenFormatter = new Intl.NumberFormat('ja-JP', {
  style: 'currency',
  currency: 'JPY',
  maximumFractionDigits: 0,
})

/** Whole-yen currency, e.g. `￥1,234,567`. */
export function formatYen(value: number): string {
  return yenFormatter.format(value)
}

const unitPriceFormatter = new Intl.NumberFormat('ja-JP', {
  style: 'currency',
  currency: 'JPY',
  maximumFractionDigits: 4,
})

/** Per-share yen, retaining the ledger's supported four decimal places. */
export function formatUnitPriceYen(value: number): string {
  return unitPriceFormatter.format(value)
}

export function formatLocalAmount(value: string, currency: 'JPY' | 'USD'): string {
  const [whole, decimals] = value.split('.')
  const amount = (whole ?? '').replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  return `${amount}${decimals === undefined ? '' : `.${decimals}`} ${currency}`
}

/** Display only a derived per-share expectation at whole-yen or cent precision.
 * Exact source amounts use formatLocalAmount; this does not round the saved result.
 */
export function formatExpectedProfit(value: string, currency: 'JPY' | 'USD'): string {
  const places = currency === 'USD' ? 2 : 0
  const negative = value.startsWith('-')
  const [whole, fraction = ''] = (negative ? value.slice(1) : value).split('.')
  const exactFraction = fraction.replace(/0+$/, '')
  if (exactFraction.length <= places) {
    const amount = exactFraction ? `${whole}.${exactFraction}` : whole
    return formatLocalAmount(negative && /[1-9]/.test(amount) ? `-${amount}` : amount, currency)
  }

  const units = BigInt(whole + fraction.slice(0, places))
  if (units === 0n) {
    const limit = currency === 'USD' ? '0.01' : '1'
    return `${formatLocalAmount(limit, currency)}未満の${negative ? '損失' : '利益'}`
  }
  // Compare the original decimal digit so half-unit ties round symmetrically.
  const rounded = (units + (Number(fraction[places]) >= 5 ? 1n : 0n))
    .toString().padStart(places + 1, '0')
  const integer = places ? rounded.slice(0, -places) : rounded
  const rest = places ? rounded.slice(-places).replace(/0+$/, '') : ''
  const amount = `${negative ? '-' : ''}${integer}${rest ? `.${rest}` : ''}`
  return `約${formatLocalAmount(amount, currency)}`
}

const fractionPercentStyle = new Intl.NumberFormat('ja-JP', { style: 'percent', maximumFractionDigits: 4 })

/** Fraction in the published assessment, e.g. 0.2 is 20%, not 0.2%. */
export function formatFraction(value: string): string {
  return fractionPercentStyle.format(Number(value))
}

/** Signed comparisons distinguish a rounded zero from genuine parity. */
export function formatComparisonFraction(value: string): string {
  const number = Number(value)
  if (number === 0) return '0%'
  const formatted = formatFraction(value)
  if (formatted === '-0%') return '0%未満'
  return formatted === '0%' ? '0%超' : formatted
}

const valueDiscountStyle = new Intl.NumberFormat('ja-JP', {
  style: 'percent', minimumFractionDigits: 1, maximumFractionDigits: 1,
})

/** 割安度は1桁。0.0%に丸められる増減も、価格と価値の一致とは区別する。 */
export function formatValueDiscount(value: string): string {
  const formatted = valueDiscountStyle.format(Number(value))
  if (formatted !== '0.0%' && formatted !== '-0.0%') return formatted
  if (!/[1-9]/.test(value)) return '0.0%'
  return value.startsWith('-') ? '0%未満' : '0%超'
}

/** A rounded probability is not the same as an impossible or certain outcome. */
export function formatProbability(value: string): string {
  if (/^-?0+(?:\.0+)?$/.test(value)) return '0%'
  const formatted = formatFraction(value)
  // The published value is a fixed decimal string; Number can round it to 1.
  if (formatted === '0%') return '0.0001%未満'
  return formatted === '100%' && !/^0*1(?:\.0+)?$/.test(value) ? '99.9999%超' : formatted
}

interface PctOptions {
  readonly digits?: number
  readonly sign?: boolean
}

const signedRate = (maximumFractionDigits: number) => new Intl.NumberFormat('ja-JP', {
  minimumFractionDigits: 1, maximumFractionDigits, signDisplay: 'exceptZero', useGrouping: false,
})
const returnPct = signedRate(1)
const smallReturnPct = signedRate(4)

/** Format a value already in percent, e.g. 12.3 as `12.3%`. */
export function formatPct(value: number, { digits = 1, sign = false }: PctOptions = {}): string {
  // 1円の値動きが ±0.0% に見えないよう、0.1% 未満だけ桁を増やす。
  if (sign && digits === 1) {
    return `${(Math.abs(value) < 0.1 ? smallReturnPct : returnPct).format(value)}%`
  }
  const prefix = sign && value > 0 ? '+' : ''
  return `${prefix}${value.toFixed(digits)}%`
}

/** 実測の保有損益は、表示桁に満たない増減も横ばいと区別する。 */
export function formatHoldingPnlPct(value: number): string {
  const formatted = formatPct(value, { sign: true })
  if (value === 0 || formatted !== '0.0%') return formatted
  return value > 0 ? '0%超' : '0%未満'
}
