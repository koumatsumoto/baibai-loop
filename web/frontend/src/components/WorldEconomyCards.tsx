import { useId, useState } from 'react'
import { ChevronRight } from 'lucide-react'

import type { WorldTicObservation, WorldView } from '../api/types'
import { formatGroupedDecimal, formatJstDateTime, formatPct, formatSignedChange } from '../lib/format'
import { cn } from '../lib/utils'
import { capitalHistory, type CapitalHistoryCategory, comparableMacroHistories, HOUSEHOLD_CONSUMPTION_METRICS, householdConsumptionComparison, householdConsumptionNote, GROWTH, HISTORY_METRICS, macroHistory, growthBand, growthObservation, growthRateLabel, industrialProductionComparison, knownValue, PRODUCTION_METRICS, provisionalProduction, quarterLabel, retailObservationNote, retailVolumeComparison, REAL_TRADE_METRICS, realTradeComparison, provisionalTradeVolume, ticComparison, type GrowthMetric, type HistoryMetric } from '../lib/world-presentation'
import { WORLD_COUNTRY_PATHS, WORLD_OTHER_LAND, WORLD_SMALL_AREAS, WORLD_VIEW_BOX } from '../lib/world-geography'
import { NumericText, SvgNumericContent } from './NumericText'
import { SectionCard } from './SectionCard'
import { JapanMarketObservationCard, UsBankDelinquencyCard, UsFundingObservationCard } from './MarketObservationCards'
import { CardDisclosureSummary } from './ui/card'

type Area = WorldView['areas'][number]
type Observation = WorldView['macro'][number]
type Capital = WorldView['capital'][number]
type Policy = WorldView['policies'][number]
type Receipt = NonNullable<Observation['receipt']>
const METRIC_LABEL = {
  real_gdp_qoq: '実質GDP・前期比', real_gdp_yoy: '実質GDP・前年同期比',
  real_exports_qoq: '実質輸出・前期比', real_exports_yoy: '実質輸出・前年同期比',
  real_imports_qoq: '実質輸入・前期比', real_imports_yoy: '実質輸入・前年同期比',
  real_household_consumption_qoq: '実質民間消費・前期比', real_household_consumption_yoy: '実質民間消費・前年同期比',
  real_gdp_acceleration_pp: '成長の加減速', headline_cpi_yoy: '物価・前年同月比',
  policy_rate: '政策金利', policy_rate_change_bp: '政策金利の変化',
  industrial_production_yoy: '鉱工業生産（建設除く）・前年同月比',
  manufacturing_production_yoy: '製造業生産・前年同月比',
  retail_trade_volume_yoy: '小売販売数量・前年同月比',
  pmi_manufacturing: '製造業PMI', pmi_services: 'サービス業PMI',
} as const satisfies Record<Observation['metric'], string>

const UNKNOWN = { missing: '未確認', not_supported: '対象外', withdrawn: '取下げ' } as const

function periodLabel(row: Observation) {
  if (row.frequency === 'quarterly') return quarterLabel(row.period_start)
  return row.frequency === 'monthly' ? row.period_start.slice(0, 7).replace('-', '/') : row.period_start
}

function unknownText(row: Observation | undefined) {
  return row && row.status !== 'observed' ? UNKNOWN[row.status] : '未観測'
}

function growthText(row: Observation | undefined, metric: GrowthMetric) {
  const value = knownValue(row)
  return value !== null ? growthRateLabel(value, metric) : unknownText(row)
}

/** Only the retained OECD GDP sources explicitly mark provisional observations. */
function provisionalGdp(row: Observation | undefined) {
  return !!row && (row.metric === 'real_gdp_qoq' || row.metric === 'real_gdp_yoy')
    && knownValue(row) !== null
    && (row.receipt?.source_id === 'world_oecd_g20_gdp' || row.receipt?.source_id === 'world_oecd_extra_gdp')
    && row.definition.includes('source observation status P')
}

function GrowthValue({ row, metric, className }: { row: Observation | undefined, metric: GrowthMetric, className?: string }) {
  const value = <NumericText className={className} text={growthText(row, metric)} />
  return provisionalGdp(row) ? <span className="grid shrink-0 text-right">{value}<span className="type-meta font-normal text-muted-foreground">暫定</span></span> : value
}

function GrowthScale({ metric }: { metric: GrowthMetric }) {
  const { low, near, high } = GROWTH[metric]
  const format = (n: number) => formatPct(n, { sign: true })
  const number = (n: number) => <NumericText text={format(n)} />
  const bands = [
    { band: 'low', label: <>{number(low)}以下</> },
    { band: 'negative', label: <>{number(low)}超〜{number(-near)}以下</> },
    { band: 'neutral', label: <>{number(-near)}超〜{number(near)}未満</> },
    { band: 'positive', label: <>{number(near)}以上〜{number(high)}未満</> },
    { band: 'high', label: <>{number(high)}以上</> },
    { band: 'missing', label: '未観測・未確認等' },
  ] as const
  return <ul aria-label="実質GDPの色の範囲" className="flex flex-wrap gap-x-3 gap-y-1 type-meta text-muted-foreground">
    {bands.map(({ band, label }) => <li key={band} className="flex items-center gap-1">
      <span aria-hidden="true" className={cn('world-swatch', 'world-band-' + band)} /><span>{label}</span>
    </li>)}
  </ul>
}

export function WorldMapCard({ view, area, metric, selectArea, selectMetric }: {
  view: WorldView, area: Area, metric: GrowthMetric,
  selectArea: (id: string) => void, selectMetric: (metric: GrowthMetric) => void,
}) {
  const missingId = useId()
  const observed = (id: string) => growthObservation(view, id, metric)
  const count = view.areas.filter(item => knownValue(observed(item.area_id)) !== null).length
  const provisionalCount = view.areas.filter(item => provisionalGdp(observed(item.area_id))).length
  const countryCount = view.areas.filter(item => item.kind === 'country').length
  const areaById = new Map(view.areas.map(item => [item.area_id, item]))
  const worldTitle = '実質GDP・' + GROWTH[metric].label
  const areaTitle = (id: string) => (areaById.get(id)?.name ?? id) + '：' + growthText(observed(id), metric) + (provisionalGdp(observed(id)) ? '（暫定）' : '')
  const mapClass = (id: string) => {
    const band = growthBand(knownValue(observed(id)), metric)
    return cn('world-map-region cursor-pointer', band !== 'missing' && 'world-band-' + band)
  }
  const fill = (id: string) => knownValue(observed(id)) === null ? 'url(#' + missingId + ')' : undefined
  return <SectionCard title="世界の景気" description={<span className="type-meta">{quarterLabel(view.common_quarter)} · 観測 {count}/{view.areas.length}圏{provisionalCount > 0 && '（暫定' + provisionalCount + '圏）'}</span>} hint={<div className="grid gap-2">
    <p>同じ暦四半期の実質GDPを比較します。前期比は季節調整済み・非年率、前年同期比は別の指標です。欠測や対象外は0として扱わず、別の期の値も埋めません。境界は丸め前の値で固定し、景気を示す色は投資判断や順位ではありません。</p>
    <p>地図の面積は経済規模を表しません。ユーロ圏は別枠の集計で、個別国と合算しません。境界は簡略化した統計範囲であり、主権を示すものではありません。Made with <a className="underline underline-offset-2" href="https://www.naturalearthdata.com/about/terms-of-use/" target="_blank" rel="noreferrer noopener">Natural Earth</a>（公開ドメイン）。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-3">
      <div className="grid max-w-sm grid-cols-2 gap-1" role="group" aria-label="成長率の指標">
        {(Object.keys(GROWTH) as GrowthMetric[]).map(item => <button key={item} type="button" aria-pressed={metric === item}
          className={cn('route-choice min-h-11 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring', metric === item && 'bg-selection text-foreground font-semibold')}
          onClick={() => selectMetric(item)}>{GROWTH[item].label}</button>)}
      </div>
      <svg role="img" aria-label={worldTitle + 'の地図。経済圏は地図または一覧から選択できます。'} viewBox={WORLD_VIEW_BOX} className="w-full h-auto rounded-lg bg-surface-subtle">
        <defs><pattern id={missingId} patternUnits="userSpaceOnUse" width="5" height="5"><rect width="5" height="5" className="world-map-missing-base" /><path d="M0 5L5 0" className="world-map-missing-line" /></pattern></defs>
        <path d={WORLD_OTHER_LAND} className="world-map-land" fillRule="evenodd" />
        {Object.entries(WORLD_COUNTRY_PATHS).map(([id, d]) => <path key={id} data-area={id} d={d} className={mapClass(id)} fill={fill(id)}
          fillRule="evenodd" vectorEffect="non-scaling-stroke" onClick={() => { if (areaById.has(id)) selectArea(id) }}>
          <title>{areaTitle(id)}</title>
        </path>)}
        {Object.entries(WORLD_SMALL_AREAS).map(([id, [x, y]]) => <circle key={id} data-area={id} cx={x} cy={y} r={4}
          fill={fill(id)} className={mapClass(id)} vectorEffect="non-scaling-stroke" onClick={() => { if (areaById.has(id)) selectArea(id) }}><title>{areaTitle(id)}</title></circle>)}
        {Object.hasOwn(WORLD_COUNTRY_PATHS, area.area_id) && <path d={WORLD_COUNTRY_PATHS[area.area_id]} fill="none" className="world-map-selected" aria-hidden="true" vectorEffect="non-scaling-stroke" />}
        {WORLD_SMALL_AREAS[area.area_id] && <circle cx={WORLD_SMALL_AREAS[area.area_id][0]} cy={WORLD_SMALL_AREAS[area.area_id][1]} r={5.5} fill="none" className="world-map-selected" aria-hidden="true" vectorEffect="non-scaling-stroke" />}
      </svg>
      <GrowthScale metric={metric} />
      <button type="button" aria-pressed={area.area_id === 'EA'} onClick={() => selectArea('EA')} className={cn('route-choice flex min-h-11 items-center justify-between gap-2 px-3 type-body text-left focus-visible:outline-2 focus-visible:outline-ring', area.area_id === 'EA' && 'bg-selection text-foreground font-semibold')}><span>ユーロ圏（集計）</span><GrowthValue row={observed('EA')} metric={metric} /></button>
      <div className="flex items-center justify-between gap-3 rounded-lg bg-surface-subtle p-3" aria-live="polite">
        <div><p className="type-meta text-muted-foreground">選択中</p><p className="type-heading">{area.name}</p></div>
        <GrowthValue className="type-heading" row={observed(area.area_id)} metric={metric} />
      </div>
      <details className="type-body">
        <CardDisclosureSummary>経済圏一覧（{countryCount}圏＋ユーロ圏）</CardDisclosureSummary>
        <ul aria-label={worldTitle + 'の経済圏別一覧'} className="mt-2 grid grid-cols-2 gap-1 sm:grid-cols-3 lg:grid-cols-4">
          {view.areas.map(item => <li key={item.area_id} className="min-w-0">
            <button type="button" aria-pressed={item.area_id === area.area_id}
              className={cn('route-choice flex min-h-11 w-full items-center justify-between gap-1.5 rounded-lg px-2 text-left focus-visible:outline-2 focus-visible:outline-ring', item.area_id === area.area_id && 'bg-selection text-foreground')}
              onClick={() => selectArea(item.area_id)}>
              <span className="min-w-0 wrap-anywhere type-meta">{item.name}{item.kind === 'aggregate' && '（集計）'}</span>
              <GrowthValue className="shrink-0 type-body font-medium" row={observed(item.area_id)} metric={metric} />
            </button>
          </li>)}
        </ul>
      </details>
    </div>
  </SectionCard>
}

function latest(view: WorldView, areaId: string, metric: Observation['metric']) {
  return view.macro.filter(row => row.area_id === areaId && row.metric === metric)
    .sort((left, right) => right.period_end.localeCompare(left.period_end))[0]
}

function NumberValue({ row, className = 'type-heading' }: { row: Observation | undefined, className?: string }) {
  const value = knownValue(row)
  if (value === null || !row) return <span className="type-body text-muted-foreground">{unknownText(row)}</span>
  const formatted = row.metric === 'real_gdp_qoq' || row.metric === 'real_gdp_yoy' ? growthRateLabel(value, row.metric)
    : row.unit === 'percentage_point' ? formatSignedChange(value, 'pp')
    : row.unit === 'basis_point' ? formatSignedChange(value, 'bp')
    : row.unit === 'percent' ? row.metric === 'policy_rate' ? formatPct(value) : formatSignedChange(value)
    : new Intl.NumberFormat('ja-JP', { maximumFractionDigits: 1, minimumFractionDigits: 1 }).format(value === 0 ? 0 : value)
  return <span className={className}><NumericText text={formatted} />{row.upper_value != null && row.upper_value !== value && <>〜<NumericText text={formatPct(row.upper_value)} /></>}</span>
}

function MetricValue({ row, metric, period, previous }: { row: Observation | undefined, metric: Observation['metric'], period?: string, previous?: Observation }) {
  return <div className="grid min-w-0 gap-1">
    <dt className="type-meta text-muted-foreground">{METRIC_LABEL[metric]}</dt>
    <dd><NumberValue row={row} /></dd>
    {(row || period) && <dd className="type-meta text-muted-foreground">{row ? periodLabel(row) : period}{provisionalGdp(row) && ' · 暫定'}</dd>}
    {previous && <dd className="type-meta text-muted-foreground">最後の実測 <NumberValue row={previous} className="text-foreground" />（{periodLabel(previous)}）</dd>}
  </div>
}

export function SourceReference({ receipt }: { receipt: Receipt }) {
  return <span className="type-meta text-muted-foreground">
    <a className="text-foreground underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-ring"
      href={receipt.source_url} target="_blank" rel="noreferrer noopener">出典</a>
    {' · 受領 '}<time dateTime={receipt.received_at}>{formatJstDateTime(receipt.received_at)} JST</time>
    {receipt.edition && <> · {receipt.edition}</>}
  </span>
}

export function WorldMarketObservations({ areaId, observation }: { areaId: string, observation: WorldView['market_observation'] }) {
  if (!observation) return null
  if (areaId === 'JP') return <JapanMarketObservationCard observation={observation} />
  if (areaId === 'US') return <>
    <UsFundingObservationCard observation={observation} />
    {observation.us_bank_delinquency && <UsBankDelinquencyCard observation={observation.us_bank_delinquency} />}
  </>
  return null
}

function historyNote(row: Observation | undefined) {
  const sourceId = row?.receipt?.source_id
  const provisionalDirect = provisionalGdp(row) || (sourceId === 'world_bis_headline_cpi'
    && row?.definition.includes('source observation status P'))
  if (knownValue(row) !== null && (provisionalProduction(row) || provisionalTradeVolume(row) || provisionalDirect)) return '暫定値を含む'
  if (row?.receipt?.source_id === 'world_oecd_g20_trade_volume' && row.status === 'missing'
    && row.definition.includes('source-estimated value excluded')) return '推計値のため比較なし'
  return householdConsumptionNote(row) ?? retailObservationNote(row)
}

function HistoryTrend({ view, areaId }: { view: WorldView, areaId: string }) {
  const [metric, selectMetric] = useState<HistoryMetric>('real_gdp_qoq')
  const [comparisonArea, selectComparisonArea] = useState('')
  return <WorldHistoryView view={view} areaId={areaId} metric={metric} selectMetric={selectMetric}
    comparisonArea={comparisonArea} selectComparisonArea={selectComparisonArea} />
}

export function WorldHistoryView({ view, areaId, metric, selectMetric, comparisonArea, selectComparisonArea }: {
  view: WorldView, areaId: string, metric: HistoryMetric, selectMetric: (metric: HistoryMetric) => void,
  comparisonArea?: string, selectComparisonArea?: (areaId: string) => void,
}) {
  const trend = macroHistory(view, areaId, metric)
  const label = METRIC_LABEL[metric]
  const available = new Set(view.macro.map(row => row.metric))
  const valueLabel = (value: number) => metric === 'real_gdp_qoq' || metric === 'real_gdp_yoy' ? growthRateLabel(value, metric) : formatSignedChange(value)
  const period = (date: string) => trend?.quarterly ? quarterLabel(date) : date.slice(0, 7).replace('-', '/')
  const points = trend?.points ?? []
  const options = selectComparisonArea || comparisonArea ? comparableMacroHistories(view, areaId, metric, trend) : []
  const comparison = options.find(item => item.area.area_id === comparisonArea)
  const eaScope = metric === 'headline_cpi_yoy' ? 'EA（BIS集計）' : trend?.quarterly ? 'EA21' : 'EA20'
  const areaName = (area: Area) => area.name + (area.area_id === 'EA' ? ' · ' + eaScope : '')
  const primaryArea = view.areas.find(area => area.area_id === areaId)
  const primaryName = primaryArea ? areaName(primaryArea) : areaId
  const historySeries = (id: string, name: string, rows: typeof points, second = false) => ({
    id, name, points: rows, second,
    observed: rows.flatMap((point, index) => point.value === null ? [] : [{ ...point, index, value: point.value }]),
  })
  const series = [historySeries(areaId, primaryName, points),
    ...(comparison ? [historySeries(comparison.area.area_id, areaName(comparison.area), comparison.points, true)] : [])]
  const observed = series.flatMap(item => item.observed)
  const extent = Math.max(1, Math.ceil(Math.max(0, ...observed.map(point => Math.abs(point.value)))))
  const x = (index: number) => 49 + 281 * index / Math.max(1, points.length - 1)
  const y = (value: number) => 50 - 39 * value / extent
  // Each line has its own explicit gaps but shares the selected area's calendar and axis.
  const path = (item: typeof series[number]) => item.observed.map(({ index, value }) => (index > 0 && item.points[index - 1]?.value != null ? 'L' : 'M') + x(index) + ' ' + y(value)).join(' ')
  const ticks = [...new Set([0, Math.floor((points.length - 1) / 2), points.length - 1])]
  return <section aria-label="選択経済圏の指標の推移" className="grid min-w-0 gap-2 border-t pt-3">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <p className="type-body font-medium">指標の推移</p>
      <select aria-label="履歴の指標" value={metric} onChange={event => selectMetric(event.target.value as HistoryMetric)}
        className="min-h-11 min-w-0 max-w-full rounded-lg border bg-surface px-2 type-body text-foreground focus-visible:outline-2 focus-visible:outline-ring">
        {HISTORY_METRICS.map(([group, metrics]) => {
          const options = metrics.filter(item => item === metric || available.has(item))
          return options.length > 0 && <optgroup key={group} label={group}>{options.map(item =>
            <option key={item} value={item}>{METRIC_LABEL[item]}</option>)}</optgroup>
        })}
      </select>
      {selectComparisonArea && options.length > 0 && <select aria-label="比較する経済圏（同一受領版）" value={comparison?.area.area_id ?? ''}
        onChange={event => selectComparisonArea(event.target.value)} className="min-h-11 min-w-0 max-w-full rounded-lg border bg-surface px-2 type-body text-foreground focus-visible:outline-2 focus-visible:outline-ring">
        <option value="">比較なし</option>
        {options.map(({ area }) => <option key={area.area_id} value={area.area_id}>{areaName(area)}</option>)}
      </select>}
    </div>
    {!trend ? <p className="type-meta text-muted-foreground">この指標の観測期は未収録です。</p> : <>
      <figure className="grid min-w-0 gap-2">
        <figcaption className="flex flex-wrap justify-between gap-x-2 type-meta text-muted-foreground">
          <span>{period(points[0]!.period)}〜{period(points.at(-1)!.period)}{trend.anchor?.receipt && ' · 同一受領版'}
            {areaId === 'EA' && !comparison && <> · {eaScope}</>}</span>
          {!comparison && <span>観測 {trend.count}/{points.length}{trend.quarterly ? '期' : 'か月'}</span>}
        </figcaption>
        {comparison && <div className="flex flex-wrap gap-x-4 gap-y-1 type-meta text-muted-foreground" aria-label="同じ観測期間の比較">
          {series.map(item => <span key={item.id} className="flex items-center gap-1">
            <svg aria-hidden="true" className="h-2 w-4 shrink-0" viewBox="0 0 16 8"><line x1={0} x2={16} y1={4} y2={4}
              strokeWidth={2} className={item.second ? 'stroke-primary-ink' : 'stroke-chart-1'} strokeDasharray={item.second ? '4 3' : undefined} /></svg>
            {item.name} · 観測 {item.observed.length}/{points.length}{trend.quarterly ? '期' : 'か月'}{item.second && '（破線）'}
          </span>)}
        </div>}
        {points.at(-1)?.row && <div className="flex flex-wrap items-baseline justify-between gap-2">
          <span className="type-meta text-muted-foreground">{comparison && primaryName + ' · '}最新収録期 · {period(points.at(-1)!.period)}</span>
          <NumberValue row={points.at(-1)!.row} className="type-body font-medium" />
        </div>}
        {series.some(item => item.observed.length > 1) ? <svg role="img" aria-label={'同一受領原本の' + label + 'の推移' + (comparison ? ' · ' + series.map(item => item.name).join('と') : '')} viewBox="0 0 340 115" className="w-full h-auto overflow-visible">
          {[-extent, 0, extent].map(value => <g key={value}>
            <line x1={49} x2={330} y1={y(value)} y2={y(value)} className={value === 0 ? 'stroke-border-strong' : 'stroke-border'} />
            <text x={45} y={y(value) + 4} textAnchor="end" className="type-meta fill-muted-foreground"><SvgNumericContent text={formatSignedChange(value)} /></text>
          </g>)}
          {series.map(item => <g key={item.id}>
            <path d={path(item)} className={item.second ? 'stroke-primary-ink fill-none' : 'stroke-chart-1 fill-none'}
              strokeDasharray={item.second ? '4 3' : undefined} strokeWidth={1.8} strokeLinejoin="round" />
            {item.observed.map(({ index, value, row, period: day }) => <circle key={day} cx={x(index)} cy={y(value)}
              r={item.observed.length > 37 ? 1.8 : 2.5} className={cn(item.second ? 'stroke-primary-ink' : 'stroke-chart-1', historyNote(row) ? 'fill-surface' : item.second ? 'fill-primary-ink' : 'fill-chart-1')}>
              <title>{(comparison ? item.name + ' · ' : '') + period(day) + '：' + valueLabel(value) + (historyNote(row) ? ' · ' + historyNote(row) : '')}</title>
            </circle>)}
          </g>)}
          {ticks.map(index => <text key={index} x={x(index)} y={112} textAnchor={index === 0 ? 'start' : index === points.length - 1 ? 'end' : 'middle'}
            className="type-meta fill-muted-foreground">{period(points[index]!.period)}</text>)}
        </svg> : <p className="type-meta text-muted-foreground">{observed.length === 1 ? '同一受領版の実測は1件です。' : '期間の実測は未観測です。'}</p>}
        {observed.some(({ row }) => historyNote(row)) && <p className="type-meta text-muted-foreground">○ 暫定値を含む</p>}
      </figure>
      <details className="type-body">
        <CardDisclosureSummary>各期の数値・出典</CardDisclosureSummary>
        <table className="mt-2 w-full text-left type-meta" aria-label={label + 'の観測期別数値'}>
          <thead><tr className="text-muted-foreground"><th scope="col" className="py-1 font-medium">観測期</th>
            {series.map(item => <th key={item.id} scope="col" className="py-1 text-right font-medium">{comparison ? item.name : '実測 / 状態'}</th>)}
          </tr></thead>
          <tbody>{points.map(({ period: day }, index) => <tr key={day} className="border-t">
            <th scope="row" className="py-2 pr-2 font-normal">{period(day)}</th>
            {series.map(item => {
              const { row, value } = item.points[index]!
              return <td key={item.id} className="py-2 text-right">{value === null ? <span className="text-muted-foreground">{unknownText(row)}</span> : <NumericText text={valueLabel(value)} />}
                {historyNote(row) && <span className="ml-1 text-muted-foreground">{historyNote(row)}</span>}</td>
            })}
          </tr>)}</tbody>
        </table>
        {trend.anchor?.receipt && <div className="mt-2 grid gap-1">
          <p className="type-meta text-muted-foreground report-prose">{comparison && primaryName + ' · '}{periodLabel(trend.anchor)}の定義：{trend.anchor.definition}</p>
          {comparison?.anchor && comparison.anchor.definition !== trend.anchor.definition && <p className="type-meta text-muted-foreground report-prose">{areaName(comparison.area)} · {periodLabel(comparison.anchor)}の定義：{comparison.anchor.definition}</p>}
          <SourceReference receipt={trend.anchor.receipt} />
        </div>}
      </details>
    </>}
  </section>
}

const PRODUCTION_LABELS = ['鉱工業生産（建設除く）', '製造業生産'] as const
type ProductionComparison = NonNullable<ReturnType<typeof industrialProductionComparison>>

function QuantityChangeValue({ row, extent }: { row: Observation | undefined, extent?: number }) {
  const value = knownValue(row)
  const note = value !== null && (provisionalProduction(row) || provisionalTradeVolume(row)) ? '暫定値を含む' : householdConsumptionNote(row) ?? retailObservationNote(row)
  if (value === null || !row) return <span className="type-meta text-muted-foreground">{unknownText(row)}{note && ' · ' + note}</span>
  return <div className="grid min-w-0 gap-1">
    <span><NumberValue row={row} className="type-body font-medium" />{note && <span className="type-meta text-muted-foreground"> {note}</span>}</span>
    {extent !== undefined && <svg aria-hidden="true" className="h-2 w-full" preserveAspectRatio="none" viewBox="0 0 100 12">
      <path className="stroke-border" d="M0 6h100" strokeWidth="1.5" />
      {value !== 0 && <line x1={50} x2={50 + 50 * value / extent} y1={6} y2={6} stroke={value > 0 ? 'var(--chart-1)' : 'var(--loss)'} strokeWidth={6} />}
      <path className="stroke-foreground" d="M50 0v12" vectorEffect="non-scaling-stroke" />
    </svg>}
  </div>
}

function ProductionComparison({ comparison, area }: { comparison: ProductionComparison, area: Area }) {
  const { month, rows, selected, counts, extent, latest: newer } = comparison
  const areaName = (item: Area) => item.area_id === 'EA' ? 'ユーロ圏20か国（EA20）' : item.name
  const receipts = [...new Map(rows.flatMap(({ pair }) => PRODUCTION_METRICS.flatMap(metric => {
    const receipt = pair[metric]?.receipt
    return receipt ? [[[receipt.source_id, receipt.request_key, receipt.body_sha256, receipt.received_at].join(':'), receipt] as const] : []
  }))).entries()]
  return <section aria-label="生産数量の前年同月比" className="grid min-w-0 gap-3 border-t pt-3">
    <div>
      <p className="type-heading">生産数量・前年同月比</p>
      {month ? <p className="type-meta text-muted-foreground">同月比較 · {month.slice(0, 7).replace('-', '/')}</p>
        : <p className="type-meta text-muted-foreground" role="status">同月比較の観測圏が不足</p>}
      {area.area_id === 'EA' && <p className="type-meta text-muted-foreground">{areaName(area)}</p>}
    </div>
    {month && <>
      <dl className="grid min-w-0 grid-cols-2 gap-3">{PRODUCTION_METRICS.map((metric, index) => <div className="grid min-w-0 gap-1" key={metric}>
        <dt className="type-meta text-muted-foreground">{PRODUCTION_LABELS[index]} · {counts[index]}/{rows.length}圏</dt>
        <dd><QuantityChangeValue row={selected[metric]} extent={extent} /></dd>
      </div>)}</dl>
      <details className="type-body">
        <CardDisclosureSummary>経済圏別の同月比較</CardDisclosureSummary>
        <p className="mt-2 type-meta text-muted-foreground">0中心・共通目盛り ±<NumericText text={formatPct(extent)} /></p>
        <table className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">経済圏</th>{PRODUCTION_LABELS.map(label => <th key={label} scope="col" className="px-1 py-1 font-medium">{label}</th>)}</tr></thead>
          <tbody>{rows.map(({ area: item, pair }) => <tr key={item.area_id} className={cn('border-t', item.area_id === area.area_id && 'bg-surface-subtle')}>
            <th scope="row" className="py-2 pr-1 font-medium wrap-anywhere">{areaName(item)}</th>
            {PRODUCTION_METRICS.map(metric => <td key={metric} className="p-1 align-top"><QuantityChangeValue row={pair[metric]} extent={extent} /></td>)}
          </tr>)}</tbody>
        </table>
        {receipts.length > 0 && <div className="mt-2 grid gap-1">{receipts.map(([key, receipt]) => <SourceReference receipt={receipt} key={key} />)}</div>}
      </details>
    </>}
    {newer.length > 0 && <div className="grid gap-2">
      <p className="type-meta text-muted-foreground">別の観測期（同月比較の対象外）</p>
      <dl className="grid grid-cols-2 gap-3">{newer.map(row => <div key={row.metric} className="grid min-w-0 gap-1">
        <dt className="type-meta text-muted-foreground">{METRIC_LABEL[row.metric]}</dt>
        <dd><QuantityChangeValue row={row} /></dd><dd className="type-meta text-muted-foreground">{periodLabel(row)}</dd>
      </div>)}</dl>
    </div>}
    {!month && newer.length === 0 && <p className="type-meta text-muted-foreground">この経済圏は未観測</p>}
  </section>
}

type RetailComparison = NonNullable<ReturnType<typeof retailVolumeComparison>>

function RetailComparison({ comparison, area }: { comparison: RetailComparison, area: Area }) {
  const { month, rows, selected, count, extent, other, last } = comparison
  const areaName = (item: Area) => item.area_id === 'EA' ? 'ユーロ圏20か国（EA20）' : item.name
  const receipts = [...new Map(rows.flatMap(({ row }) => {
    const receipt = row?.receipt
    return receipt ? [[[receipt.source_id, receipt.request_key, receipt.body_sha256, receipt.received_at].join(':'), receipt] as const] : []
  })).entries()]
  return <section aria-label="小売販売数量の前年同月比" className="grid min-w-0 gap-3 border-t pt-3">
    <div>
      <p className="type-heading">小売販売数量・前年同月比</p>
      <p className="type-meta text-muted-foreground">自動車・二輪車を除く{month && ' · ' + month.slice(0, 7).replace('-', '/') + ' · ' + count + '/' + rows.length + '圏'}</p>
      {!month && <p className="type-meta text-muted-foreground" role="status">同月比較の観測圏が不足</p>}
      {area.area_id === 'EA' && <p className="type-meta text-muted-foreground">{areaName(area)}</p>}
    </div>
    {month && <>
      <QuantityChangeValue row={selected} extent={extent} />
      <details className="type-body">
        <CardDisclosureSummary>経済圏別の小売数量・同月比較</CardDisclosureSummary>
        <p className="mt-2 type-meta text-muted-foreground">0中心・共通目盛り ±<NumericText text={formatPct(extent)} /></p>
        <table className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">経済圏</th><th scope="col" className="px-1 py-1 font-medium">前年同月比</th></tr></thead>
          <tbody>{rows.map(({ area: item, row }) => <tr key={item.area_id} className={cn('border-t', item.area_id === area.area_id && 'bg-surface-subtle')}>
            <th scope="row" className="py-2 pr-1 font-medium wrap-anywhere">{areaName(item)}</th>
            <td className="p-1 align-top"><QuantityChangeValue row={row} extent={extent} /></td>
          </tr>)}</tbody>
        </table>
        {receipts.length > 0 && <div className="mt-2 grid gap-1">{receipts.map(([key, receipt]) => <SourceReference receipt={receipt} key={key} />)}</div>}
      </details>
    </>}
    {(other || last) && <dl className="grid gap-2 type-meta text-muted-foreground">
      {other && <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-2"><dt>別の観測期（{periodLabel(other)}）</dt><dd><QuantityChangeValue row={other} /></dd></div>}
      {last && <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-2"><dt>最後の比較可能値（{periodLabel(last)}）</dt><dd><QuantityChangeValue row={last} /></dd></div>}
    </dl>}
    {!month && !other && !last && <p className="type-meta text-muted-foreground">この経済圏は未観測</p>}
  </section>
}

type RealTradeComparison = NonNullable<ReturnType<typeof realTradeComparison>>

function RealTradeComparison({ comparison, area }: { comparison: RealTradeComparison, area: Area }) {
  const { quarter, rows, selected, count, extent, hasActual } = comparison
  const groupLabels = ['前期比', '前年同期比'] as const
  const subjectLabels = ['財・サービス輸出', '財・サービス輸入'] as const
  const receipts = [...new Map(rows.flatMap(({ pair }) => REAL_TRADE_METRICS.flat().flatMap(metric => {
    const receipt = pair[metric]?.receipt
    return receipt ? [[[receipt.source_id, receipt.request_key, receipt.body_sha256, receipt.received_at].join(':'), receipt] as const] : []
  }))).entries()]
  return <section aria-label="実質の財・サービス貿易" className="grid min-w-0 gap-3 border-t pt-3">
    <div>
      <p className="type-heading">実質輸出・輸入</p>
      <p className="type-meta text-muted-foreground">国民経済計算 · {quarterLabel(quarter)} · 4指標実測 {count}/{rows.length}圏</p>
      {area.area_id === 'EA' && <p className="type-meta text-muted-foreground">ユーロ圏21か国（EA21）</p>}
    </div>
    {!hasActual ? <p className="type-meta text-muted-foreground" role="status">GDPと同じ四半期は未観測です。</p> : <>
      <dl className="grid grid-cols-2 gap-3">{subjectLabels.map((subject, index) => <div key={subject} className="grid gap-1 min-w-0">
        <dt className="type-meta text-muted-foreground">{subject}</dt>
        {REAL_TRADE_METRICS.map((group, position) => <dd key={groupLabels[position]} className="grid gap-0.5">
          <span className="type-meta text-muted-foreground">{groupLabels[position]}</span>
          <QuantityChangeValue row={selected[group[index]!]} extent={extent[position]} />
        </dd>)}
      </div>)}</dl>
      <details className="type-body">
        <CardDisclosureSummary>経済圏別の同四半期比較</CardDisclosureSummary>
        <p className="mt-2 type-meta text-muted-foreground">前期比 / 前年同期比（0中心・各共通目盛り ±<NumericText text={formatPct(extent[0]!)} /> / ±<NumericText text={formatPct(extent[1]!)} />）</p>
        <table className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">経済圏</th>{subjectLabels.map(label => <th key={label} scope="col" className="px-1 py-1 font-medium">{label}</th>)}</tr></thead>
          <tbody>{rows.map(({ area: item, pair }) => <tr key={item.area_id} className={cn('border-t', item.area_id === area.area_id && 'bg-surface-subtle')}>
            <th scope="row" className="py-2 pr-1 font-medium wrap-anywhere">{item.area_id === 'EA' ? 'ユーロ圏21か国（EA21）' : item.name}</th>
            {subjectLabels.map((subject, index) => <td key={subject} className="p-1 align-top">
              {REAL_TRADE_METRICS.map((group, position) => <div key={groupLabels[position]} className="mb-1"><QuantityChangeValue row={pair[group[index]!]} extent={extent[position]} /></div>)}
            </td>)}
          </tr>)}</tbody>
        </table>
        {receipts.length > 0 && <div className="mt-2 grid gap-1">{receipts.map(([key, receipt]) => <SourceReference receipt={receipt} key={key} />)}</div>}
      </details>
    </>}
  </section>
}

type HouseholdConsumptionComparison = NonNullable<ReturnType<typeof householdConsumptionComparison>>

function HouseholdConsumptionComparison({ comparison, area }: { comparison: HouseholdConsumptionComparison, area: Area }) {
  const { quarter, rows, selected, count } = comparison
  const periods = ['前期比（非年率）', '前年同期比'] as const
  const receipts = [...new Map(rows.flatMap(({ pair }) => HOUSEHOLD_CONSUMPTION_METRICS.flatMap(metric => {
    const receipt = pair[metric]?.receipt
    return receipt ? [[[receipt.source_id, receipt.request_key, receipt.body_sha256, receipt.received_at].join(':'), receipt] as const] : []
  }))).entries()]
  return <section aria-label="実質民間最終消費支出" className="grid min-w-0 gap-3 border-t pt-3">
    <div>
      <p className="type-heading">実質民間消費</p>
      <p className="type-meta text-muted-foreground">家計・対家計非営利団体 · {quarterLabel(quarter)} · 2指標実測 {count}/{rows.length}圏</p>
      {area.area_id === 'EA' && <p className="type-meta text-muted-foreground">ユーロ圏21か国（EA21）</p>}
    </div>
    <dl className="grid grid-cols-2 gap-3">{HOUSEHOLD_CONSUMPTION_METRICS.map((metric, index) => <div key={metric} className="grid min-w-0 gap-1">
      <dt className="type-meta text-muted-foreground">{periods[index]}</dt><dd><QuantityChangeValue row={selected[metric]} /></dd>
    </div>)}</dl>
    <details className="type-body">
      <CardDisclosureSummary>経済圏別の実質民間消費・同四半期比較</CardDisclosureSummary>
      <table className="mt-2 w-full table-fixed text-left type-meta" aria-label="経済圏別の実質民間消費・同四半期比較">
        <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">経済圏</th>{periods.map(period => <th key={period} scope="col" className="px-1 py-1 font-medium">{period}</th>)}</tr></thead>
        <tbody>{rows.map(({ area: item, pair }) => <tr key={item.area_id} className={cn('border-t', item.area_id === area.area_id && 'bg-surface-subtle')}>
          <th scope="row" className="py-2 pr-1 font-medium wrap-anywhere">{item.name}{item.area_id === 'EA' && '（EA21）'}</th>
          {HOUSEHOLD_CONSUMPTION_METRICS.map(metric => <td key={metric} className="p-1 align-top"><QuantityChangeValue row={pair[metric]} /></td>)}
        </tr>)}</tbody>
      </table>
      {receipts.length > 0 && <div className="mt-2 grid gap-1">{receipts.map(([key, receipt]) => <SourceReference receipt={receipt} key={key} />)}</div>}
    </details>
  </section>
}

export function WorldCountryDetail({ view, area }: { view: WorldView, area: Area }) {
  const id = area.area_id
  const qoq = growthObservation(view, id, 'real_gdp_qoq')
  const yoy = growthObservation(view, id, 'real_gdp_yoy')
  const cpi = latest(view, id, 'headline_cpi_yoy')
  const policy = latest(view, id, 'policy_rate')
  const policyReceipt = policy?.receipt
  const previousPolicy = policy?.status === 'missing' && policyReceipt
    ? view.macro.filter(row => row.area_id === id && row.metric === 'policy_rate'
      && knownValue(row) !== null && row.period_end < policy.period_end
      && row.receipt?.source_id === policyReceipt.source_id && row.receipt.request_key === policyReceipt.request_key
      && row.receipt.body_sha256 === policyReceipt.body_sha256 && row.receipt.received_at === policyReceipt.received_at)
      .sort((left, right) => right.period_end.localeCompare(left.period_end))[0]
    : undefined
  const consumption = householdConsumptionComparison(view, id)
  const tradeVolume = realTradeComparison(view, id)
  const retail = retailVolumeComparison(view, id)
  const production = industrialProductionComparison(view, id)
  const extra = (['real_gdp_acceleration_pp', 'policy_rate_change_bp', 'pmi_manufacturing', 'pmi_services'] as const)
    .map(metric => metric === 'real_gdp_acceleration_pp'
      ? view.macro.find(row => row.area_id === id && row.metric === metric && row.period_start === view.common_quarter)
      : latest(view, id, metric))
    .filter((row): row is Observation => row !== undefined)
  const otherGrowth = (['real_gdp_qoq', 'real_gdp_yoy'] as const)
    .filter(metric => knownValue(growthObservation(view, id, metric)) === null)
    .map(metric => latest(view, id, metric))
    .filter((row): row is Observation => !!row && row.period_start !== view.common_quarter)
  const productionRows = production ? [...PRODUCTION_METRICS.map(metric => production.selected[metric]), ...production.latest] : []
  const reports = [qoq, yoy, cpi, policy, previousPolicy, ...extra, ...otherGrowth, ...(consumption ? HOUSEHOLD_CONSUMPTION_METRICS.map(metric => consumption.selected[metric]) : []), ...(tradeVolume ? REAL_TRADE_METRICS.flat().map(metric => tradeVolume.selected[metric]) : []), retail?.selected, retail?.other, retail?.last, ...productionRows].filter((row): row is Observation => !!row)
  return <>
    <SectionCard title={area.name + 'の経済'} hint={<div className="grid gap-2">
      <p>世界地図と実質GDPは同じ比較期です。物価・政策金利は各指標の最新期間。最新値の欠測を過去の値で補いません。最後の実測値はその観測日とともに表示します。政策金利の適用制度は各出典の定義を確認してください。</p>
      {area.kind === 'aggregate' && <p>ユーロ圏は掲載各国を足した値ではなく、出典の集計値です。</p>}
      {consumption && <p>実質民間消費はOECD国民経済計算の家計・対家計非営利団体の最終消費支出（連鎖実質、季節・暦調整）です。前期比は非年率。小売販売数量や企業売上とは別で、GDPと同じ四半期だけ比較します。欠測や推計値に別の期・国の値を入れません。</p>}
      {tradeVolume && <p>実質輸出・輸入はOECD国民経済計算の財・サービスの連鎖数量、季節・暦調整値です。前期比は非年率、前年同期比は別の指標。GDPと同じ四半期のみ比較し、月次の税関品目別名目貿易額や企業売上とは異なります。</p>}
      {retail && <p>小売数量はOECDの季節・暦調整済み指数（自動車・二輪車を除く、2015年=100）から同一受領版で計算した前年同月比です。実測4圏以上の最新月だけ横比較します。家計消費全体や企業売上とは異なり、推計値・欠測は比較に使いません。ユーロ圏はEA20です。</p>}
      {production && <p>生産数量はOECDの季節・暦調整済み指数から同一受領版で計算した前年同月比です。両指標の実測が4圏以上ある最新月を横比較します。これは表示条件であり、観測や投資の判定条件ではありません。欠測に別月の数値を入れません。生産数量のユーロ圏はEA20で、GDPとは集計範囲が異なります。</p>}
    </div>} padded>
      <div className="grid min-w-0 gap-4">
        <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <MetricValue row={qoq} metric="real_gdp_qoq" period={quarterLabel(view.common_quarter)} />
          <MetricValue row={yoy} metric="real_gdp_yoy" period={quarterLabel(view.common_quarter)} />
          <MetricValue row={cpi} metric="headline_cpi_yoy" />
          <MetricValue row={policy} metric="policy_rate" previous={previousPolicy} />
        </dl>
        {otherGrowth.length > 0 && <div className="grid gap-2 border-t pt-3"><p className="type-meta text-muted-foreground">別の観測期（地図の比較対象外）</p>
          <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">{otherGrowth.map(row => <MetricValue key={row.metric} row={row} metric={row.metric} />)}</dl>
        </div>}
        {extra.length > 0 && <dl className="grid grid-cols-2 gap-3 border-t pt-3 sm:grid-cols-4">{extra.map(row => <MetricValue key={row.metric} row={row} metric={row.metric} />)}</dl>}
        {consumption && <HouseholdConsumptionComparison comparison={consumption} area={area} />}
        {tradeVolume && <RealTradeComparison comparison={tradeVolume} area={area} />}
        {retail && <RetailComparison comparison={retail} area={area} />}
        {production && <ProductionComparison comparison={production} area={area} />}
        <HistoryTrend view={view} areaId={id} />
        {reports.length > 0 && <details className="type-body"><CardDisclosureSummary>指標の出典・定義</CardDisclosureSummary>
          <div className="mt-2 grid gap-2">{reports.map(row => <div key={row.metric + row.period_start} className="grid gap-1 border-b pb-2 last:border-0 last:pb-0">
            <p className="font-medium">{METRIC_LABEL[row.metric]} · {periodLabel(row)}</p>
            <p className="type-meta text-muted-foreground report-prose">{row.definition}</p>
            {row.receipt && <SourceReference receipt={row.receipt} />}
          </div>)}</div>
        </details>}
      </div>
    </SectionCard>
  </>
}

const CAPITAL_CATEGORIES = { direct: '直接投資', portfolio: '証券投資', other: 'その他投資' } as const
const CAPITAL_PRIORITY = new Set(['JP', 'US', 'CN', 'IN', 'ID', 'EA'])
const signedBillionAmount = new Intl.NumberFormat('ja-JP', { minimumFractionDigits: 1, maximumFractionDigits: 1, signDisplay: 'exceptZero' })

function CapitalAmount({ value, currency }: { value: number | null | undefined, currency?: string }) {
  if (value == null) return <span className="type-meta text-muted-foreground">未確認</span>
  return <><NumericText text={formatGroupedDecimal(String(value))} />{currency && <span className="type-meta"> {currency}</span>}</>
}

function CapitalDetails({ row }: { row: Capital }) {
  return <div className="grid min-w-0 gap-1 border-t pt-2">
    <p className="type-body font-medium">{CAPITAL_CATEGORIES[row.category]}</p>
    {row.net_reconciliation === 'inconsistent_reported_net' && <p className="type-meta text-muted-foreground">原表不整合 · 純流入の比較対象外</p>}
    <dl className="grid grid-cols-2 gap-2 type-meta">
      <div><dt className="text-muted-foreground">資産取得</dt><dd className="wrap-anywhere"><CapitalAmount value={row.assets} currency={row.currency} /></dd></div>
      <div><dt className="text-muted-foreground">負債増加</dt><dd className="wrap-anywhere"><CapitalAmount value={row.liabilities} currency={row.currency} /></dd></div>
      {row.reported_net != null && <div className="col-span-2"><dt className="text-muted-foreground">原表純額（{row.reported_net_basis === 'assets_minus_liabilities' ? '資産−負債' : '負債−資産'}）</dt><dd className="wrap-anywhere"><CapitalAmount value={row.reported_net} currency={row.currency} /></dd></div>}
    </dl>
    <p className="type-meta text-muted-foreground report-prose">{row.definition}</p>
    <SourceReference receipt={row.receipt} />
  </div>
}

export function WorldCapitalHistory({ view, area, category, selectCategory }: {
  view: WorldView, area: Area, category: CapitalHistoryCategory, selectCategory: (category: CapitalHistoryCategory) => void,
}) {
  if (!view.capital.some(row => row.area_id === area.area_id)) return null
  const history = capitalHistory(view, area.area_id, category)
  const points = history?.points ?? []
  const observed = points.flatMap(point => point.value === null ? [] : [point.value])
  const extent = Math.max(1, Math.ceil(Math.max(0, ...observed.map(value => Math.abs(value) / 1e9))))
  const step = 281 / Math.max(1, points.length)
  const x = (index: number) => 49 + step * (index + .5)
  const y = (value: number) => 53 - 41 * value / extent
  const width = Math.min(12, step * .64)
  const ticks = [...new Set([0, Math.floor((points.length - 1) / 2), points.length - 1])]
  const describe = (point: typeof points[number]) => quarterLabel(point.period) + '：'
    + (point.row?.net_reconciliation === 'inconsistent_reported_net' ? '原表不整合'
      : point.value === null ? '未確認' : formatGroupedDecimal(String(point.value)) + ' ' + history!.anchor.currency)
  return <details className="mt-3 min-w-0 border-t pt-3 type-body">
    <CardDisclosureSummary>{area.name}の資本移動の推移</CardDisclosureSummary>
    <div className="grid min-w-0 gap-2">
      <select aria-label="資本移動の履歴区分" value={category} onChange={event => selectCategory(event.target.value as CapitalHistoryCategory)}
        className="min-h-11 w-fit max-w-full rounded-lg border bg-surface px-2 type-body text-foreground focus-visible:outline-2 focus-visible:outline-ring">
        {Object.entries(CAPITAL_CATEGORIES).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select>
      {!history ? <p className="type-meta text-muted-foreground">この区分の観測期は未収録です。</p> : <>
        <figure className="grid min-w-0 gap-2">
          <figcaption className="flex flex-wrap justify-between gap-x-2 type-meta text-muted-foreground">
            <span>{quarterLabel(points[0]!.period)}〜{quarterLabel(points.at(-1)!.period)} · 同一受領版 · 10億 {history.anchor.currency}</span>
            <span>実測 {history.count}/{points.length}期{history.inconsistent > 0 && ' · 原表不整合 ' + history.inconsistent + '期'}</span>
          </figcaption>
          <p className="type-meta text-muted-foreground">各期の純流入（負債増加−資産取得・非季調）。上の比較期とは別。</p>
          {observed.length > 0 ? <svg role="img" aria-label={area.name + 'の' + CAPITAL_CATEGORIES[category] + '・四半期純流入'} viewBox="0 0 340 132" className="w-full h-auto overflow-visible">
            {[-extent, 0, extent].map(value => <g key={value}>
              <line x1={49} x2={330} y1={y(value)} y2={y(value)} className={value === 0 ? 'stroke-border-strong' : 'stroke-border'} />
              <text x={45} y={y(value) + 4} textAnchor="end" className="type-meta fill-muted-foreground"><SvgNumericContent text={signedBillionAmount.format(value)} /></text>
            </g>)}
            {points.map((point, index) => point.value === null
              ? point.row?.net_reconciliation === 'inconsistent_reported_net' ? <text key={point.period} x={x(index)} y={108}
                textAnchor="middle" className="type-meta fill-muted-foreground">×<title>{describe(point)}</title></text> : null
              : point.value === 0 ? <circle key={point.period} cx={x(index)} cy={y(0)} r={2} className="fill-chart-1 stroke-chart-edge">
                <title>{describe(point)}</title></circle>
              : <rect key={point.period} x={x(index) - width / 2} y={Math.min(y(point.value / 1e9), y(0))} width={width}
                height={Math.abs(y(point.value / 1e9) - y(0))} className="fill-chart-1"><title>{describe(point)}</title></rect>)}
            {ticks.map(index => <text key={index} x={x(index)} y={128} textAnchor={index === 0 ? 'start' : index === points.length - 1 ? 'end' : 'middle'}
              className="type-meta fill-muted-foreground">{quarterLabel(points[index]!.period)}</text>)}
          </svg> : <p className="type-meta text-muted-foreground">この区分の利用可能な純流入は未確認です。</p>}
          {(history.count < points.length || observed.includes(0)) && <p className="type-meta text-muted-foreground">
            {[history.inconsistent > 0 && '× 原表不整合', history.count < points.length && '利用可能な値がない期は棒なし', observed.includes(0) && '● 実測0'].filter(Boolean).join(' · ')}
          </p>}
          <ul className="sr-only" aria-label="資本移動の各期の数値・状態">{points.map(point => <li key={point.period}>{describe(point)}</li>)}</ul>
        </figure>
        <SourceReference receipt={history.anchor.receipt} />
      </>}
    </div>
  </details>
}

const TIC_BASIS = {
  foreign_net_us_acquisition: '外国による米国証券の純取得',
  us_net_foreign_sales: '米国による外国証券の純売却',
  net_long_term_inflow: '長期証券の純額',
  foreign_liability_increase: '外国保有の米国短期証券・預り負債等の増減',
  bank_net_liability_increase: '銀行の純ドル負債増減',
  net_dollar_portfolio_inflow: 'TIC総計（混合）',
} as const satisfies Record<WorldTicObservation['basis'], string>
const TIC_MEASURES = { securities_transaction: '証券取引', other_acquisition_adjustment: 'その他取得の調整', adjusted_acquisition: '調整後取得', custody_liability_change: '預り負債等の変化', bank_liability_change: '銀行負債の変化', mixed_portfolio_inflow: '混合総計' } as const satisfies Record<WorldTicObservation['measure'], string>
const TIC_SECTORS = { total: '合計', private: '民間', official: '公的' } as const
const ticMonth = (month: string) => month.slice(0, 7).replace('-', '/')

function TicValue({ row, extent }: { row: WorldTicObservation | undefined, extent?: number }) {
  if (!row) return <span className="type-meta text-muted-foreground">未収録</span>
  const value = row.value_usd_billion
  return <div className="grid min-w-0 gap-1">
    <NumericText text={signedBillionAmount.format(value)} className="font-medium" />
    {extent !== undefined && <svg className="h-2 w-full" aria-hidden="true" preserveAspectRatio="none" viewBox="0 0 100 12">
      <path className="stroke-border" d="M0 6h100" strokeWidth="1.5" />
      {value !== 0 && <line x1={50} x2={50 + 50 * value / extent} y1={6} y2={6} stroke="var(--chart-1)" strokeWidth={6} />}
      <path className="stroke-foreground" d="M50 0v12" vectorEffect="non-scaling-stroke" />
    </svg>}
  </div>
}

function WorldTicPanel({ rows, areaId }: { rows: readonly WorldTicObservation[], areaId: string }) {
  const comparison = ticComparison(rows)
  if (!comparison) return null
  const { anchor, months, primary, extent, original } = comparison
  const columns = <>{months.map(month => <th className="px-1 py-1 text-right font-medium wrap-anywhere" key={month} scope="col"><time dateTime={month}>{ticMonth(month)}</time></th>)}</>
  return <details open={areaId === 'US'} className="group mt-3 min-w-0 border-t pt-3 type-body">
    <summary className="route-choice flex min-h-11 list-none items-center justify-between gap-2 px-2 py-2 focus-visible:outline-2 focus-visible:outline-ring">
      <span className="grid min-w-0 gap-1"><span className="type-heading">米国の証券・資金移動（月次TIC）</span>
        <span className="type-meta text-muted-foreground">米国報告の対外集計（国別配分ではない） · {ticMonth(months[0]!)}〜{ticMonth(months[months.length - 1]!)}</span></span>
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 transition-transform group-open:rotate-90" />
    </summary>
    <div className="grid min-w-0 gap-3 py-3">
      <p className="type-meta text-muted-foreground">10億米ドル · 非季調 · 同一受領版 · 0中心（共通 ±<NumericText text={signedBillionAmount.format(extent).replace('+', '')} />）</p>
      <table aria-label="米国月次TICの主要6系列" className="w-full table-fixed text-left type-meta">
        <thead><tr className="text-muted-foreground"><th className="w-[36%] py-1 font-medium" scope="col">原表の主要系列</th>{columns}</tr></thead>
        <tbody>{primary.map(series => <tr key={series.id} className="border-t">
          <th className="py-2 pr-1 font-medium wrap-anywhere" scope="row">{series.label}</th>
          {series.points.map((row, index) => <td className="p-1 text-right align-middle wrap-anywhere" key={months[index]}><TicValue row={row} extent={extent} /></td>)}
        </tr>)}</tbody>
      </table>
      <p className="type-meta text-muted-foreground">外国証券の正値は米国による純売却。総計は調整後の長期証券取得・預り負債・銀行負債の変化を含むため、上の行を合算しません。</p>
      <details className="type-body">
        <CardDisclosureSummary>収録した原表系列・符号の定義</CardDisclosureSummary>
        <table aria-label="米国月次TICの収録原表系列" className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th className="w-[36%] py-1 font-medium" scope="col">原表行（10億米ドル）</th>{columns}</tr></thead>
          <tbody>{original.map(({ row, points }) => <tr key={row.series_id} className="border-t">
            <th scope="row" className="py-2 pr-1 text-left font-medium wrap-anywhere">{row.source_line} · {row.source_label}<span className="block type-meta text-muted-foreground font-normal">{TIC_SECTORS[row.sector]} · {TIC_MEASURES[row.measure]} · {TIC_BASIS[row.basis]}</span></th>
            {points.map((point, index) => <td className="p-1 text-right align-middle wrap-anywhere" key={months[index]}><TicValue row={point} /></td>)}
          </tr>)}</tbody>
        </table>
        <p className="mt-2 type-meta text-muted-foreground">民間区分には国際・地域機関を含みます。</p>
        <p className="mt-2 type-meta text-muted-foreground report-prose">{anchor.definition}</p>
      </details>
      <div className="grid gap-1"><p className="type-meta text-muted-foreground">米財務省TIC · 原表公表 <time dateTime={anchor.published_on}>{anchor.published_on}</time></p><SourceReference receipt={anchor.receipt} /></div>
    </div>
  </details>
}

export function WorldCapitalCard({ view, area }: { view: WorldView, area: Area }) {
  const periods = Array.from(new Set(view.capital.map(row => row.period_start))).sort().reverse()
  const [periodChoice, setPeriodChoice] = useState<string | null>(null)
  const [historyCategory, selectHistoryCategory] = useState<CapitalHistoryCategory>('portfolio')
  const period = periodChoice !== null && periods.includes(periodChoice) ? periodChoice : view.capital_common_quarter
  const matched = period === null ? [] : view.capital.filter(row => row.period_start === period)
  const groups = view.areas.map(item => ({ area: item, rows: matched.filter(row => row.area_id === item.area_id) })).filter(group => group.rows.length > 0)
  const completeAt = (quarter: string | null) => [...CAPITAL_PRIORITY].filter(id => Object.keys(CAPITAL_CATEGORIES).every(category =>
    view.capital.some(row => row.period_start === quarter && row.area_id === id && row.category === category && row.net_inflow != null))).length
  const complete = completeAt(period)
  return <SectionCard title="資本移動" description={period === null ? '同期間の純流入は未確認' : quarterLabel(period) + ' · 純流入 · 重点圏 ' + complete + '/6圏で3区分確認' + (complete < 4 ? '（試用）' : '')}
    hint={<div className="grid gap-2"><p>国際収支の実際の金融取引。純流入は負債増加−資産取得の向きです。通貨と原表の符号は保持し、為替評価、残高、株価や国内補助金とは区別します。異なる通貨を合計・順位付けしません。</p>{(view.tic?.length ?? 0) > 0 && <p>米国の月次TICは四半期の国際収支と別の統計です。対外取引・負債変化等の原表値で、直接投資、最終投資家の国別配分、為替や株価への影響を示しません。</p>}</div>} padded>
    {periods.length > 1 && <label className="mb-3 flex items-center gap-2 type-meta text-muted-foreground">比較期<select aria-label="資本移動の比較期" value={period ?? ''} onChange={event => setPeriodChoice(event.target.value)} className="min-h-11 min-w-0 rounded-lg border bg-surface px-2 type-body text-foreground focus-visible:outline-2 focus-visible:outline-ring">{period === null && <option value="">未確認</option>}{periods.map(day => <option key={day} value={day}>{quarterLabel(day)}（{completeAt(day)}/6圏）</option>)}</select></label>}
    {groups.length === 0 ? <p className="type-body text-muted-foreground" role="status">比較できる実取引は未確認です。</p> : <div className="grid min-w-0 divide-y">
      {groups.map(group => <details key={group.area.area_id} className="group min-w-0 type-body py-2">
        <summary className="route-choice flex min-h-11 list-none items-center justify-between gap-3 px-2 py-2 focus-visible:outline-2 focus-visible:outline-ring">
          <span className="grid flex-1 min-w-0 gap-2 sm:grid-cols-[minmax(0,7rem)_repeat(3,minmax(0,1fr))] sm:items-start">
            <span className={cn('type-heading', area.area_id === group.area.area_id && 'text-primary-ink')}>{group.area.name}</span>
            {Object.entries(CAPITAL_CATEGORIES).map(([category, label]) => {
              const row = group.rows.find(item => item.category === category)
              return <span key={category} className="flex min-w-0 items-baseline justify-between gap-2 sm:block">
                <span className="type-meta text-muted-foreground">{label}</span>
                <span className="block text-right wrap-anywhere">{row?.net_reconciliation === 'inconsistent_reported_net' ? <span className="type-meta text-muted-foreground">原表不整合</span> : <CapitalAmount value={row?.net_inflow} currency={row?.currency} />}</span>
              </span>
            })}
          </span><ChevronRight aria-hidden="true" className="size-4 shrink-0 transition-transform group-open:rotate-90" />
        </summary>
        <div className="grid gap-3 py-3">{group.rows.map(row => <CapitalDetails key={row.category} row={row} />)}</div>
      </details>)}
      {!groups.some(group => group.area.area_id === area.area_id) && <p className="pt-3 type-meta text-muted-foreground">{area.name}の同期間の資料は未確認です。</p>}
    </div>}
    <WorldCapitalHistory view={view} area={area} category={historyCategory} selectCategory={selectHistoryCategory} />
    <WorldTicPanel rows={view.tic ?? []} areaId={area.area_id} />
  </SectionCard>
}

const POLICY_STATUS = { announced: '発表', effective: '施行', expired: '終了', implementation_reported: '実施報告' } as const satisfies Record<Policy['status'], string>
const FACT_MEANING = { upper_limit: '上限', paid: '交付・支払', approved: '承認', actual: '実績', target: '目標', statutory_rate: '制度税率' } as const satisfies Record<NonNullable<Policy['facts']>[number]['meaning'], string>

function PolicyEvent({ item, area }: { item: Policy, area: Area | undefined }) {
  return <details className="group min-w-0 type-body py-2">
    <summary className="route-choice flex min-h-11 list-none items-center justify-between gap-2 px-2 focus-visible:outline-2 focus-visible:outline-ring">
      <span className="grid min-w-0 gap-1">
        <span className="type-meta text-muted-foreground">{area?.name ?? item.area_id} · {item.sector} · <time dateTime={item.published_on}>{item.published_on}</time></span>
        <span className="type-heading wrap-anywhere">{item.title}</span>
        <span className="type-meta text-primary-ink">{POLICY_STATUS[item.status]}</span>
      </span><ChevronRight aria-hidden="true" className="size-4 shrink-0 transition-transform group-open:rotate-90" />
    </summary>
    <div className="grid gap-2 py-3 px-2">
      <p className="type-body report-prose">{item.scope}</p>
      {(item.effective_from || item.effective_through) && <p className="type-meta text-muted-foreground">
        適用期間 {item.effective_from ?? '開始未確認'}〜{item.effective_through ?? '終了未確認'}
      </p>}
      {(item.facts?.length ?? 0) > 0 && <dl className="grid gap-2 border-y py-2">{item.facts?.map((fact, i) => <div key={fact.label + i} className="flex min-w-0 justify-between items-baseline gap-3">
        <dt className="type-meta text-muted-foreground wrap-anywhere">{fact.label}（{FACT_MEANING[fact.meaning]}）</dt>
        <dd className="text-right wrap-anywhere"><NumericText text={fact.unit === '%' ? formatPct(fact.value) : formatGroupedDecimal(String(fact.value))} />{fact.unit !== '%' && <span className="type-meta"> {fact.unit}</span>}</dd>
      </div>)}</dl>}
      {item.next_research && <div><p className="type-meta text-muted-foreground">企業で次に確認すること</p><p className="type-body report-prose">{item.next_research}</p></div>}
      <SourceReference receipt={item.receipt} />
    </div>
  </details>
}

export function WorldPolicyCard({ view, area }: { view: WorldView, area: Area }) {
  const events = [...view.policies].sort((a, b) => Number(b.area_id === area.area_id) - Number(a.area_id === area.area_id) || b.published_on.localeCompare(a.published_on))
  return <SectionCard title="政策・産業" description="各公表時点の状態" hint={<p>発表・施行・終了・実施報告を分けます。公表時点の状態であり、現在も適用されていることを保証しません。上限・承認・支払・実投資・目標は別の値で、政策の規模を企業の売上や利益に直接入れません。調査に必要な公表資料だけを収録します。</p>} padded>
    {events.length === 0 ? <p className="type-body text-muted-foreground" role="status">保存された公式政策の観測はまだありません。</p> : <div className="grid divide-y">
      {events.map(item => <PolicyEvent key={item.event_id} item={item} area={view.areas.find(a => a.area_id === item.area_id)} />)}
    </div>}
  </SectionCard>
}
