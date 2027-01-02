import { isCalendarDay, isZonedTimestamp } from '../lib/format'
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
    && (value.renovation_orders === undefined || nullable(value.renovation_orders, renovationOrders))
    && (value.us_bank_delinquency === undefined || nullable(value.us_bank_delinquency, usBankDelinquency))
}

