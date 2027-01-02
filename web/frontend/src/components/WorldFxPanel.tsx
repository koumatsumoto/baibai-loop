import { useState } from 'react'

import type { WorldFxFrame, WorldView } from '../api/types'
import { formatJstDateTime, formatSignedChange } from '../lib/format'
import { cn } from '../lib/utils'
import { NumericText, SvgNumericContent } from './NumericText'
import { SectionCard } from './SectionCard'
import { CardDisclosureSummary } from './ui/card'

const monthOrdinal = (value: string) => Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7))
const monthLabel = (ordinal: number) => String(Math.floor((ordinal - 1) / 12)) + '/' + String((ordinal - 1) % 12 + 1).padStart(2, '0')
const FX_YEARS = [1, 3, 5] as const
type FxYears = typeof FX_YEARS[number]
const rateNumber = new Intl.NumberFormat('ja-JP', { maximumSignificantDigits: 6, minimumSignificantDigits: 3 })

function rateAt(row: WorldFxFrame | undefined, currency: string) {
  return row?.quotes.find(item => item.currency === currency)?.jpy_per_currency ?? null
}

function changeAt(value: number | null, prior: number | null) {
  return value === null || prior === null ? null : (value / prior - 1) * 100
}

function Rate({ value }: { value: number | null }) {
  return value === null ? <span className="type-meta text-muted-foreground">未観測</span> : <><NumericText text={rateNumber.format(value)} /> 円</>
}

function Change({ value }: { value: number | null }) {
  return value === null ? <span className="type-meta text-muted-foreground">未比較</span> : <NumericText text={formatSignedChange(value)} />
}

function ReferenceTrend({ frames, currency, years }: { frames: readonly WorldFxFrame[], currency: string, years: FxYears }) {
  const latest = frames.at(-1)
  if (!latest) return null
  const end = monthOrdinal(latest.observed_at)
  const first = end - years * 12
  const byMonth = new Map(frames.map(row => [monthOrdinal(row.observed_at), row]))
  const points = Array.from({ length: years * 12 + 1 }, (_, index) => {
    const row = byMonth.get(first + index)
    return { row, value: rateAt(row, currency), index }
  })
  const actual = points.flatMap(point => point.value === null || !point.row ? [] : [{ ...point, value: point.value, row: point.row }])
  const x = (index: number) => 66 + 264 * index / (points.length - 1)
  const low = Math.min(...actual.map(point => point.value))
  const high = Math.max(...actual.map(point => point.value))
  const y = (value: number) => high === low ? 42 : 10 + 64 * (high - value) / (high - low)
  // Each missing calendar month or native rate starts a new segment.
  const path = actual.map(({ index, value }) =>
    (index > 0 && points[index - 1]?.value != null ? 'L' : 'M') + x(index) + ' ' + y(value)).join(' ')
  const ticks = [...new Set([low, high])]
  return <figure className="grid min-w-0 gap-1 rounded-lg border p-2">
    <figcaption className="flex flex-wrap items-baseline justify-between gap-x-2 type-meta text-muted-foreground">
      <span>{currency}の円換算参考レート（{years}年）</span><span>観測 {actual.length}/{points.length}か月</span>
    </figcaption>
    {actual.length > 0 ? <svg role="img" aria-label={currency + 'の円換算参考レート・月次' + years + '年推移'} viewBox="0 0 340 96" className="w-full h-auto overflow-visible">
      {ticks.map(value => <g key={value}>
        <line x1={66} x2={330} y1={y(value)} y2={y(value)} className="stroke-border" />
        <text x={62} y={y(value) + 4} textAnchor="end" className="type-meta fill-muted-foreground"><SvgNumericContent text={rateNumber.format(value)} /></text>
      </g>)}
      <path d={path} className="stroke-chart-1 fill-none" strokeWidth={2} strokeLinejoin="round" />
      {actual.map(({ index, value, row }) => <circle cx={x(index)} cy={y(value)} key={index} r={actual.length > 37 ? 1.6 : 2} className="stroke-chart-1 fill-surface">
        <title>{row.observed_at + '：' + rateNumber.format(value) + ' 円'}</title>
      </circle>)}
      {[0, Math.floor((points.length - 1) / 2), points.length - 1].map(index => <text key={index} x={x(index)} y={94}
        textAnchor={index === 0 ? 'start' : index === points.length - 1 ? 'end' : 'middle'} className="type-meta fill-muted-foreground">{monthLabel(first + index)}</text>)}
    </svg> : <p className="type-meta text-muted-foreground">この通貨の期間実測は未観測です。</p>}
  </figure>
}

export function WorldFxPanel({ view, areaId }: { view: WorldView, areaId: string }) {
  const [years, selectYears] = useState<FxYears>(3)
  return <WorldFxView view={view} areaId={areaId} years={years} selectYears={selectYears} />
}

export function WorldFxView({ view, areaId, years, selectYears }: {
  view: WorldView, areaId: string, years: FxYears, selectYears: (years: FxYears) => void,
}) {

  const frames = view.fx
  const latest = frames?.at(-1)
  if (!latest || !frames) return null
  const ordinal = monthOrdinal(latest.observed_at)
  const comparisons = [{ offset: 3, label: '3か月' }, { offset: years * 12, label: years + '年' }]
  const prior = comparisons.map(({ offset }) => frames.find(row => monthOrdinal(row.observed_at) === ordinal - offset))
  const selected = latest.quotes.find(quote => quote.area_ids.includes(areaId))
  const change = (currency: string, value: number | null) => prior.map(row => changeAt(value, rateAt(row, currency)))
  const names = new Map(view.areas.map(area => [area.area_id, area.name]))
  const label = (quote: WorldFxFrame['quotes'][number]) => quote.currency === 'EUR' ? 'ユーロ圏（共通通貨）'
    : names.get(quote.area_ids[0] ?? '')
  return <SectionCard title="為替（円換算）" description={<span className="type-meta">参考レート · <time dateTime={latest.observed_at}>{latest.observed_at}</time></span>} padded
    hint={<div className="grid gap-2">
      <p>ECBの同日参考レート（1ユーロ当たり円÷1ユーロ当たり各通貨）から、現地通貨1単位当たりの円を求めた固定観測です。各月の最後の実測日で、3か月・1/3/5年前の同じ観測月が欠ける場合は補いません。図では月の欠測や参照値の欠測を線でつなぎません。正の変化はその通貨の円換算額の増加で、資産の収益率・実際の約定為替・ヘッジ効果ではありません。</p>
      <p><a href={latest.source_url} target="_blank" rel="noreferrer noopener" className="underline">ECB参考為替レート</a> · 保存受領 <time dateTime={latest.received_at}>{formatJstDateTime(latest.received_at)} JST</time>
        {latest.checked_at && <> · 同一原本の確認 <time dateTime={latest.checked_at}>{formatJstDateTime(latest.checked_at)} JST</time></>}</p>
    </div>}>
    <div className="grid gap-3 min-w-0">
      <div className="grid max-w-sm grid-cols-3 gap-1" role="group" aria-label="為替の表示期間">
        {FX_YEARS.map(year => <button key={year} type="button" aria-pressed={year === years} onClick={() => selectYears(year)}
          className={cn('route-choice min-h-11 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring', year === years && 'bg-selection text-foreground font-semibold')}>{year}年</button>)}
      </div>
      {areaId === 'JP' ? <p className="type-body">円は比較基準です。</p> : selected ? <>
        <div className="grid gap-1 rounded-lg bg-surface-subtle p-3">
          <div className="flex items-baseline justify-between gap-2"><span className="type-body font-medium">{selected.currency}（1通貨単位）</span><span className="type-heading"><Rate value={selected.jpy_per_currency} /></span></div>
          {selected.currency === 'EUR' && <span className="type-meta text-muted-foreground">ユーロ圏の共通通貨</span>}
          <dl className="grid grid-cols-2 gap-2">{change(selected.currency, selected.jpy_per_currency).map((value, index) => <div className="grid gap-0.5" key={index}>
            <dt className="type-meta text-muted-foreground">{comparisons[index]!.label}前の観測月比</dt>
            <dd className="type-body font-medium"><Change value={value} /></dd>
            {prior[index] && <dd className="type-meta text-muted-foreground"><time dateTime={prior[index].observed_at}>{prior[index].observed_at}</time> 比</dd>}
          </div>)}</dl>
        </div>
        <ReferenceTrend frames={frames} currency={selected.currency} years={years} />
      </> : <p className="type-body text-muted-foreground">この経済圏の参照通貨は未観測です。</p>}
      <details className="type-body">
        <CardDisclosureSummary>各通貨の円換算・比較</CardDisclosureSummary>
        <table className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">通貨</th><th scope="col" className="px-1 font-medium">円/通貨</th>
            {comparisons.map(({ offset, label: period }, index) => <th key={offset} scope="col" className="px-1 font-medium">{period}比{prior[index] && <span className="block type-meta">{prior[index].observed_at.slice(0, 7)}</span>}</th>)}</tr></thead>
          <tbody>{latest.quotes.map(quote => <tr key={quote.currency} className={cn('border-t', selected?.currency === quote.currency && 'bg-surface-subtle')}>
            <th scope="row" className="py-2 pr-1 font-medium wrap-anywhere">{quote.currency}<span className="block text-muted-foreground font-normal">{label(quote)}</span></th>
            <td className="p-1 align-top wrap-anywhere"><Rate value={quote.jpy_per_currency} /></td>
            {change(quote.currency, quote.jpy_per_currency).map((value, index) => <td key={index} className="p-1 align-top"><Change value={value} /></td>)}
          </tr>)}</tbody>
        </table>
      </details>
    </div>
  </SectionCard>
}
