import type { OpportunityItem } from '../api/types'

type ReportCurrency = OpportunityItem['currency']

// Saved timestamps use their own offsets; display is anchored to Asia/Tokyo.

export const EMPTY = '—'

// Shared by HTML numeric values and SVG chart labels. Only one formatted value
// qualifies: not report prose, dates, identifiers or a range.
const formattedDecimal = /^((?:約)?[-+−]?[￥¥$]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.)([0-9]+)((?: (?:JPY|USD|pp|bp)|(?:億)?円|[%％])?(?:(?:超|未満)(?:の(?:利益|損失))?)?)$/
export function formattedDecimalParts(text: string) {
  return formattedDecimal.exec(text)
}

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
  if (isCalendarDay(value)) return value
  if (!isZonedTimestamp(value)) return EMPTY
  const parts = jstClock.formatToParts(new Date(value))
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

/** Group the integer digits without rounding or removing any fractional digits. */
export function formatGroupedDecimal(value: string): string {
  const [whole, decimals] = value.split('.')
  const amount = (whole ?? '').replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  return `${amount}${decimals === undefined ? '' : `.${decimals}`}`
}

export function formatLocalAmount(value: string, currency: ReportCurrency): string {
  return `${formatGroupedDecimal(value)} ${currency}`
}

/** Round a modeled per-share amount for display only: whole yen or cents. */
function formatDerivedAmount(value: string, currency: ReportCurrency, kind: 'estimate' | 'profit'): string {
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
    const bound = `${formatLocalAmount(limit, currency)}未満`
    return kind === 'estimate' ? bound : `${bound}の${negative ? '損失' : '利益'}`
  }
  // Compare the original decimal digit so half-unit ties round symmetrically.
  const rounded = (units + (Number(fraction[places]) >= 5 ? 1n : 0n))
    .toString().padStart(places + 1, '0')
  const integer = places ? rounded.slice(0, -places) : rounded
  const rest = places ? rounded.slice(-places).replace(/0+$/, '') : ''
  const amount = `${negative ? '-' : ''}${integer}${rest ? `.${rest}` : ''}`
  return `約${formatLocalAmount(amount, currency)}`
}

export function formatEstimatedAmount(value: string, currency: ReportCurrency): string {
  return formatDerivedAmount(value, currency, 'estimate')
}

export function formatModeledProfit(value: string, currency: ReportCurrency): string {
  return formatDerivedAmount(value, currency, 'profit')
}

function decimalDelta(left: string, right: string) {
  const parts = (value: string) => {
    const [whole, fraction = ''] = value.split('.')
    return { whole, fraction }
  }
  const a = parts(left)
  const b = parts(right)
  const places = Math.max(a.fraction.length, b.fraction.length)
  const units = (value: ReturnType<typeof parts>) => BigInt(value.whole + value.fraction.padEnd(places, '0'))
  return { delta: units(a) - units(b), places }
}

/** Compare saved decimal amounts before display rounding or Number conversion. */
export function compareDecimalAmounts(left: string, right: string) {
  const { delta } = decimalDelta(left, right)
  return delta < 0n ? -1 : delta > 0n ? 1 : 0
}

/** Price movement for presentation, using the original share's terminal price and raw quote.
 * Subtract the saved decimal amounts before display rounding (not the adjusted comparison price).
 */
export function formatPriceProfit(terminal: string, quote: string, currency: ReportCurrency): string {
  const { delta, places } = decimalDelta(terminal, quote)
  const magnitude = (delta < 0n ? -delta : delta).toString().padStart(places + 1, '0')
  const decimal = places ? magnitude.slice(0, -places) + '.' + magnitude.slice(-places) : magnitude
  return formatModeledProfit((delta < 0n ? '-' : '') + decimal, currency)
}

const percentPrecision = { minimumFractionDigits: 1, maximumFractionDigits: 1 } as const
const fractionPercent = new Intl.NumberFormat('ja-JP', { ...percentPrecision, style: 'percent' })
const plainPercent = new Intl.NumberFormat('ja-JP', { ...percentPrecision, useGrouping: false })
const signedPercent = new Intl.NumberFormat('ja-JP', {
  ...percentPrecision, useGrouping: false, signDisplay: 'exceptZero',
})
const signedPoints = new Intl.NumberFormat('ja-JP', { ...percentPrecision, signDisplay: 'exceptZero' })
const ZERO_PERCENT = '0.0%'

function keepDirectionAtZero(formatted: string, sign: number, zero = ZERO_PERCENT): string {
  if (formatted !== zero && formatted !== `-${zero}`) return formatted
  return sign > 0 ? `${zero}超` : sign < 0 ? `${zero}未満` : zero
}

/** Saved decimal fractions go straight to Intl so conversion to Number cannot change a rounding tie. */
export function formatComparisonFraction(value: string): string {
  const sign = !/[1-9]/.test(value) ? 0 : value.startsWith('-') ? -1 : 1
  return keepDirectionAtZero(fractionPercent.format(value as `${number}`), sign)
}

/** Do not present a probability rounded to 0 or 100 as impossible or certain. */
export function formatProbability(value: string): string {
  if (!/[1-9]/.test(value)) return ZERO_PERCENT
  const formatted = fractionPercent.format(value as `${number}`)
  if (formatted === ZERO_PERCENT) return '0.1%未満'
  return formatted === '100.0%' && !/^0*1(?:\.0+)?$/.test(value) ? '99.9%超' : formatted
}

/** Dashboard rates are already in percent (12.3 means 12.3%). */
export function formatPct(value: number, { sign = false }: { sign?: boolean } = {}): string {
  return `${(sign ? signedPercent : plainPercent).format(value === 0 ? 0 : value)}%`
}

/** 実測の増減は、表示桁に満たない変化も横ばいと区別する。 */
export function formatSignedChange(value: number, unit: '%' | 'pp' | 'bp' = '%'): string {
  const suffix = unit === '%' ? '%' : ` ${unit}`
  const formatted = unit === '%' ? formatPct(value, { sign: true }) : signedPoints.format(value === 0 ? 0 : value) + suffix
  return keepDirectionAtZero(formatted, value, `0.0${suffix}`)
}

export function formatHoldingPnlPct(value: number): string {
  return formatSignedChange(value)
}
