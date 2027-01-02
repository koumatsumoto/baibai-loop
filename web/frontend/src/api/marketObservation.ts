import { formatJstDateTime, isCalendarDay, isZonedTimestamp } from '../lib/format'
import { counts, digest, nullable, record, text } from './valueChecks'

function marketPoint(value: unknown): boolean {
  return record(value) && isCalendarDay(value.observed_at) && isZonedTimestamp(value.received_at)
    && typeof value.value === 'number' && Number.isFinite(value.value)
}

function annualComparison(value: unknown, unit: string, difference: string): boolean {
  return record(value) && value.unit === unit
    && marketPoint(value.latest) && nullable(value.previous_year, marketPoint)
    && nullable(value[difference], rate => typeof rate === 'number' && Number.isFinite(rate))
}

function housingPeriod(value: unknown): boolean {
  return record(value) && counts(value, ['total_dwellings'])
    && Array.isArray(value.months) && value.months.length === 3 && value.months.every(marketPoint)
}

function housingComparison(value: unknown): boolean {
  return record(value) && value.unit === 'dwellings'
    && housingPeriod(value.latest) && nullable(value.previous_year, housingPeriod)
    && nullable(value.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate))
}

const HOUSING_VOLUME_SERIES = ['national_total', 'national_condominium_ge30', 'south_kanto_condominium_ge30'] as const

function existingHousingVolume(value: unknown): boolean {
  if (!record(value) || value.source_id !== 'mlit-existing-housing-volume'
    || value.unit !== 'index_2010_average_100_seasonally_adjusted'
    || !isCalendarDay(value.published_on) || !isZonedTimestamp(value.received_at)
    || !isCalendarDay(value.latest_month) || !value.latest_month.endsWith('-01') || !text(value.source_url)
    || !digest(value.body_sha256) || !digest(value.landing_sha256)
    || !Array.isArray(value.series) || value.series.length !== HOUSING_VOLUME_SERIES.length) return false
  const month = (day: string) => Number(day.slice(0, 4)) * 12 + Number(day.slice(5, 7)) - 1
  const end = month(value.latest_month)
  const period = (points: unknown, yearOffset: number) => Array.isArray(points) && points.length === 3
    && points.every((point, index) => marketPoint(point) && record(point) && point.received_at === value.received_at
      && typeof point.value === 'number' && point.value >= 0 && isCalendarDay(point.observed_at)
      && point.observed_at.endsWith('-01') && month(point.observed_at) === end - yearOffset - 2 + index)
  return value.series.every((item, index) => record(item) && item.series_id === HOUSING_VOLUME_SERIES[index]
    && nullable(item.latest, points => period(points, 0)) && nullable(item.previous_year, points => period(points, 12))
    && nullable(item.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate)
      && item.latest !== null && item.previous_year !== null))
}

const RENOVATION_ORDER_SERIES = [
  'estat-renovation-orders-housing-association-remodeling',
  'estat-renovation-orders-housing-association-repair',
  'estat-renovation-orders-nonhousing-private-remodeling',
  'estat-renovation-orders-nonhousing-private-repair',
] as const

function renovationOrders(value: unknown): boolean {
  if (!record(value) || value.unit !== 'nominal_oku_yen'
    || !isCalendarDay(value.latest_quarter) || !/-(01|04|07|10)-01$/.test(value.latest_quarter)
    || !Array.isArray(value.series) || value.series.length !== RENOVATION_ORDER_SERIES.length) return false
  const prior = String(Number(value.latest_quarter.slice(0, 4)) - 1).padStart(4, '0') + value.latest_quarter.slice(4)
  const pointAt = (point: unknown, day: string) => marketPoint(point) && record(point)
    && point.observed_at === day && typeof point.value === 'number' && point.value >= 0
  return value.series.every((item, index) => record(item) && item.series_id === RENOVATION_ORDER_SERIES[index]
    && nullable(item.latest, point => pointAt(point, value.latest_quarter as string))
    && nullable(item.previous_year, point => pointAt(point, prior))
    && nullable(item.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate)
      && item.latest !== null && record(item.previous_year) && Number(item.previous_year.value) > 0))
    && value.series.some(item => record(item) && item.latest !== null)
}

function householdComparison(value: unknown, activity: unknown): boolean {
  if (!record(value) || !record(value.household) || !record(activity)
    || !isCalendarDay(value.common_base_month) || !Array.isArray(value.household.points)
    || value.household.points.length > 12 || !Array.isArray(activity.points)) return false
  const hasBase = (points: unknown[]) => points.some(point => record(point)
    && point.observed_at === value.common_base_month && typeof point.value === 'number' && point.value > 0)
  return value.household.series_id === 'estat-dashboard-cti-household-real-2025' && value.household.unit === 'index'
    && value.household.points.every(marketPoint) && hasBase(value.household.points) && hasBase(activity.points)
    && nullable(value.recent_change, change => record(change) && isCalendarDay(change.period_start) && isCalendarDay(change.period_end)
      && ['activity_pct', 'household_pct'].every(key => typeof change[key] === 'number' && Number.isFinite(change[key])))
}

const US_BANK_DELINQUENCY_SERIES = ['fred-drblacbs', 'fred-drcclacbs'] as const

function usBankDelinquency(value: unknown): boolean {
  if (!record(value) || value.unit !== 'percent' || !Array.isArray(value.series)
    || value.series.length !== US_BANK_DELINQUENCY_SERIES.length) return false
  const quarters: number[] = []
  const valid = value.series.every((item, index) => {
    if (!record(item) || item.series_id !== US_BANK_DELINQUENCY_SERIES[index]
      || !Array.isArray(item.points) || item.points.length > 8) return false
    const confirmed = item.collection_checked_at != null || item.collection_sha256 != null
    if (confirmed && (!isZonedTimestamp(item.collection_checked_at) || !digest(item.collection_sha256))) return false
    const points = item.points
    if (!points.every((point, position) => marketPoint(point) && record(point)
      && isCalendarDay(point.observed_at) && /-(01|04|07|10)-01$/.test(point.observed_at)
      && typeof point.value === 'number' && point.value >= 0 && point.value <= 100
      && (position === 0 || point.observed_at > points[position - 1].observed_at))) return false
    quarters.push(...points.map(point => Number(point.observed_at.slice(0, 4)) * 12 + Number(point.observed_at.slice(5, 7))))
    if (item.year_on_year_pp === null) return true
    const latest = points.at(-1)
    if (!record(latest) || !isCalendarDay(latest.observed_at)
      || typeof item.year_on_year_pp !== 'number' || !Number.isFinite(item.year_on_year_pp)) return false
    const prior = String(Number(latest.observed_at.slice(0, 4)) - 1).padStart(4, '0') + latest.observed_at.slice(4)
    return points.some(point => record(point) && point.observed_at === prior
      && (confirmed || point.received_at === latest.received_at))
  })
  return valid && quarters.length > 0 && Math.max(...quarters) - Math.min(...quarters) <= 21
}

type MonthlyPoint = Record<string, unknown> & { observed_at: string, received_at: string, value: number }
const observationMonth = (date: string) => Number(date.slice(0, 4)) * 12 + Number(date.slice(5, 7))

function monthlyPoint(raw: unknown, asOf: string): raw is MonthlyPoint {
  return record(raw) && marketPoint(raw) && typeof raw.observed_at === 'string' && raw.observed_at.endsWith('-01')
    && raw.observed_at <= asOf && formatJstDateTime(raw.received_at as string).slice(0, 10) <= asOf
}

const CREDIT_CONDITIONS = [
  'boj-stock-short-loan-rate', 'boj-stock-long-loan-rate', 'boj-tankan-sme-funding-position',
  'boj-tankan-sme-lending-attitude', 'fred-drtscilm',
] as const

function creditConditions(value: unknown, asOf: string, newLoan: unknown): boolean {
  if (!record(value) || !Array.isArray(value.series) || value.series.length !== CREDIT_CONDITIONS.length) return false
  const point = (raw: unknown): raw is MonthlyPoint => monthlyPoint(raw, asOf)
  const samePoint = (a: unknown, b: unknown) => point(a) && point(b) && a.observed_at === b.observed_at
    && a.value === b.value && Date.parse(a.received_at) === Date.parse(b.received_at)
  const valid = value.series.every((row, index) => {
    if (!record(row) || row.series_id !== CREDIT_CONDITIONS[index]) return false
    const isRate = index < 2
    const isSloos = index === 4
    const offset = isSloos ? 3 : 12
    if (row.unit !== (isRate ? 'annual_percent' : 'percentage_points') || row.comparison_months !== offset
      || !nullable(row.collection_checked_at, isZonedTimestamp) || !nullable(row.collection_sha256, digest)
      || (row.collection_checked_at === null) !== (row.collection_sha256 === null)
      || (!isSloos && row.collection_checked_at !== null)) return false
    const checked = typeof row.collection_checked_at === 'string' ? row.collection_checked_at : null
    if (checked && formatJstDateTime(checked).slice(0, 10) > asOf) return false
    const periodPoint = (raw: unknown) => point(raw)
      && (isRate || (isSloos ? /-(01|04|07|10)-01$/ : /-(03|06|09|12)-01$/).test(raw.observed_at)
        && raw.value >= -100 && raw.value <= 100)
      && (!checked || Date.parse(raw.received_at) <= Date.parse(checked))
    if (!nullable(row.latest, periodPoint) || !nullable(row.comparison, periodPoint)) return false
    if (!point(row.latest)) return row.comparison === null && row.change_pp === null
    if (!point(row.comparison)) return row.comparison === null && row.change_pp === null
    return observationMonth(row.latest.observed_at) - observationMonth(row.comparison.observed_at) === offset
      && (!isSloos || checked !== null || Date.parse(row.latest.received_at) === Date.parse(row.comparison.received_at))
      && row.change_pp === row.latest.value - row.comparison.value
  })
  if (!valid || !value.series.some(row => record(row) && point(row.latest))) return false
  const common = value.common_loan_rates
  if (common === null) return true
  if (!record(common) || common.unit !== 'annual_percent' || !point(common.new_long_term) || !point(common.stock_long_term)
    || !nullable(common.stock_short_term, point)
    || common.new_long_term.observed_at !== common.stock_long_term.observed_at
    || (point(common.stock_short_term) && common.stock_short_term.observed_at !== common.new_long_term.observed_at)
    || common.new_minus_stock_long_pp !== common.new_long_term.value - common.stock_long_term.value) return false
  const retained = (p: unknown, latest: unknown) => point(p) && point(latest) && p.observed_at <= latest.observed_at
    && (p.observed_at !== latest.observed_at || samePoint(p, latest))
  return record(newLoan) && retained(common.new_long_term, newLoan.latest)
    && record(value.series[1]) && retained(common.stock_long_term, value.series[1].latest)
    && (common.stock_short_term === null || record(value.series[0]) && retained(common.stock_short_term, value.series[0].latest))
}

const ORDER_SERIES = [
  ['jp.machinery_orders', 'estat-machinery-orders-core', 'jpy-million'],
  ['us.core_capex_orders', 'fred-neworder', 'usd-million'],
] as const

function capitalGoodsOrders(value: unknown, asOf: string): boolean {
  if (!Array.isArray(value)) return false
  if (value.length === 0) return true
  if (value.length !== ORDER_SERIES.length) return false
  const point = (raw: unknown): raw is MonthlyPoint =>
    record(raw) && monthlyPoint(raw, asOf) && observationMonth(raw.observed_at) < observationMonth(asOf) && raw.value > 0
    && digest(raw.adopted_payload_sha256) && nullable(raw.checked_at, checked => isZonedTimestamp(checked)
      && Date.parse(checked) >= Date.parse(raw.received_at) && formatJstDateTime(checked).slice(0, 10) <= asOf)
  return value.every((row, index) => {
    const identity = ORDER_SERIES[index]!
    if (!record(row) || row.series_id !== identity[0] || row.source_id !== identity[1] || row.unit !== identity[2]
      || !nullable(row.latest, point) || !nullable(row.previous_month, point) || !nullable(row.previous_year, point)) return false
    const compare = (prior: unknown, change: unknown, offset: number) =>
      prior === null ? change === null : point(row.latest) && point(prior)
      && observationMonth(row.latest.observed_at) - observationMonth(prior.observed_at) === offset
      && change === 100 * (row.latest.value / prior.value - 1)
    return compare(row.previous_month, row.month_on_month_pct, 1) && compare(row.previous_year, row.year_on_year_pct, 12)
  }) && value.some(row => record(row) && point(row.latest))
}

function wagePurchasingPower(value: unknown, asOf: string, realSeries: unknown): boolean {
  if (!record(value) || !record(realSeries) || !Array.isArray(realSeries.points)
    || !isCalendarDay(value.period_month) || !value.period_month.endsWith('-01')
    || observationMonth(value.period_month) >= observationMonth(asOf)) return false
  const point = (raw: unknown): raw is MonthlyPoint => monthlyPoint(raw, asOf) && raw.value > 0
  const period = value.period_month
  const pair = (latest: unknown, prior: unknown, change: unknown) => point(latest) && latest.observed_at === period
    && (prior === null ? change === null : point(prior) && observationMonth(period) - observationMonth(prior.observed_at) === 12
      && change === 100 * (latest.value / prior.value - 1))
  if (!pair(value.nominal_latest, value.nominal_previous_year, value.nominal_yoy_pct)
    || !pair(value.real_latest, value.real_previous_year, value.real_yoy_pct) || !point(value.real_latest)) return false
  const real = value.real_latest
  const actual = realSeries.points.filter(point)
  if (!actual.some(row => row.observed_at === real.observed_at && row.value === real.value
    && Date.parse(row.received_at) === Date.parse(real.received_at))) return false
  const last = observationMonth(period)
  const sixMonths = Array.from({ length: 6 }, (_, offset) => actual.find(row => observationMonth(row.observed_at) === last - 5 + offset))
  if (sixMonths.some(row => row === undefined)) return value.recent_real_change === null
  const recent = value.recent_real_change
  // The producer owns the six-month arithmetic; validate its exact available window.
  return record(recent) && isCalendarDay(recent.period_start) && recent.period_start.endsWith('-01')
    && observationMonth(recent.period_start) === last - 2 && recent.period_end === period
    && typeof recent.change_pct === 'number' && Number.isFinite(recent.change_pct)
}

function usRealDisposableIncome(value: unknown, asOf: string): boolean {
  if (!record(value) || value.unit !== 'real_billions_2017_usd_saar'
    || !isZonedTimestamp(value.collection_checked_at) || !digest(value.collection_sha256)
    || formatJstDateTime(value.collection_checked_at).slice(0, 10) > asOf) return false
  const checked = Date.parse(value.collection_checked_at)
  const point = (raw: unknown): raw is MonthlyPoint => monthlyPoint(raw, asOf) && raw.value > 0
    && observationMonth(raw.observed_at) < observationMonth(asOf) && Date.parse(raw.received_at) <= checked
  if (!point(value.latest) || !nullable(value.previous_year, point)) return false
  if (!point(value.previous_year)) return value.previous_year === null && value.year_on_year_pct === null
  return observationMonth(value.latest.observed_at) - observationMonth(value.previous_year.observed_at) === 12
    && value.year_on_year_pct === 100 * (value.latest.value / value.previous_year.value - 1)
}

export function marketObservation(value: unknown): boolean {
  if (!record(value) || !isCalendarDay(value.as_of) || !digest(value.economic_sha256)
    || !Array.isArray(value.series)) return false
  const series = value.series
  const expected = [['jp.real_consumption', 'index'], ['jp.policy_rate', 'percent'], ['jp.10y', 'percent'],
    ['jp.consumer_confidence', 'pt'], ['jp.real_wage_index', 'index'], ['jp.unemployment', 'percent'], ['us.fed_funds.lower', 'percent'], ['us.fed_funds.upper', 'percent'], ['us.10y', 'percent'], ['credit.us_hy_oas', 'percent'], ['credit.us_ccc_oas', 'percent'], ['usd_jpy', 'jpy-per-usd'],
  ] as const
  if (series.length !== expected.length) return false
  return series.every((series, index) => record(series) && series.series_id === expected[index][0]
    && series.unit === expected[index][1] && Array.isArray(series.points) && series.points.length <= 12
    && series.points.every(marketPoint))
    && nullable(value.household_consumption, item => householdComparison(item, series[0]))
    && nullable(value.housing_starts, housingComparison)
    && nullable(value.existing_housing_volume, existingHousingVolume)
    && nullable(value.residential_price, item => annualComparison(item, 'nominal_index_2010_100', 'year_on_year_pct'))
    && nullable(value.new_long_term_loan_rate, item => annualComparison(item, 'annual_percent', 'year_on_year_pp'))
    && nullable(value.us_real_consumption, item => record(item) && annualComparison(item, 'real_billions_2017_usd_saar', 'year_on_year_pct')
      && isZonedTimestamp(item.collection_checked_at) && digest(item.collection_sha256))
    && (value.us_real_disposable_income === undefined || nullable(value.us_real_disposable_income, item => usRealDisposableIncome(item, value.as_of as string)))
    && (value.renovation_orders === undefined || nullable(value.renovation_orders, renovationOrders))
    && (value.us_bank_delinquency === undefined || nullable(value.us_bank_delinquency, usBankDelinquency))
    && (value.credit_conditions === undefined || nullable(value.credit_conditions, item => creditConditions(item, value.as_of as string, value.new_long_term_loan_rate)))
    && (value.capital_goods_orders === undefined || capitalGoodsOrders(value.capital_goods_orders, value.as_of as string))
    && (value.wage_purchasing_power === undefined || nullable(value.wage_purchasing_power, item => wagePurchasingPower(item, value.as_of as string, series[4])))
}

