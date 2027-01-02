import type { WorldFxFrame, WorldView } from '../api/types'
import { formatJstDateTime, formatSignedChange } from '../lib/format'
import { cn } from '../lib/utils'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { CardDisclosureSummary } from './ui/card'

const monthOrdinal = (value: string) => Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7))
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

export function WorldFxPanel({ view, areaId }: { view: WorldView, areaId: string }) {
  const frames = view.fx
  const latest = frames?.at(-1)
  if (!latest || !frames) return null
  const ordinal = monthOrdinal(latest.observed_at)
  const prior = [3, 12].map(offset => frames.find(row => monthOrdinal(row.observed_at) === ordinal - offset))
  const selected = latest.quotes.find(quote => quote.area_ids.includes(areaId))
  const change = (currency: string, value: number | null) => prior.map(row => changeAt(value, rateAt(row, currency)))
  const names = new Map(view.areas.map(area => [area.area_id, area.name]))
  const label = (quote: WorldFxFrame['quotes'][number]) => quote.currency === 'EUR' ? 'ユーロ圏（共通通貨）'
    : names.get(quote.area_ids[0] ?? '')
  return <SectionCard title="為替（円換算）" description={<span className="type-meta">参考レート · <time dateTime={latest.observed_at}>{latest.observed_at}</time></span>} padded
    hint={<div className="grid gap-2">
      <p>ECBの同日参考レート（1ユーロ当たり円÷1ユーロ当たり各通貨）から、現地通貨1単位当たりの円を求めた固定観測です。各月の最後の実測日で、3・12か月前の観測月が欠ける場合は補いません。正の変化はその通貨の円換算額の増加で、資産の収益率・実際の約定為替・ヘッジ効果ではありません。</p>
      <p><a href={latest.source_url} target="_blank" rel="noreferrer noopener" className="underline">ECB参考為替レート</a> · 保存受領 <time dateTime={latest.received_at}>{formatJstDateTime(latest.received_at)} JST</time>
        {latest.checked_at && <> · 同一原本の確認 <time dateTime={latest.checked_at}>{formatJstDateTime(latest.checked_at)} JST</time></>}</p>
    </div>}>
    <div className="grid gap-3 min-w-0">
      {areaId === 'JP' ? <p className="type-body">円は比較基準です。</p> : selected ? <>
        <div className="grid gap-1 rounded-lg bg-surface-subtle p-3">
          <div className="flex items-baseline justify-between gap-2"><span className="type-body font-medium">{selected.currency}（1通貨単位）</span><span className="type-heading"><Rate value={selected.jpy_per_currency} /></span></div>
          {selected.currency === 'EUR' && <span className="type-meta text-muted-foreground">ユーロ圏の共通通貨</span>}
          <dl className="grid grid-cols-2 gap-2">{change(selected.currency, selected.jpy_per_currency).map((value, index) => <div className="grid gap-0.5" key={index}>
            <dt className="type-meta text-muted-foreground">{index === 0 ? 3 : 12}か月前の観測月比</dt>
            <dd className="type-body font-medium"><Change value={value} /></dd>
            {prior[index] && <dd className="type-meta text-muted-foreground"><time dateTime={prior[index].observed_at}>{prior[index].observed_at}</time> 比</dd>}
          </div>)}</dl>
        </div>
      </> : <p className="type-body text-muted-foreground">この経済圏の参照通貨は未観測です。</p>}
      <details className="type-body">
        <CardDisclosureSummary>各通貨の円換算・比較</CardDisclosureSummary>
        <table className="mt-2 w-full table-fixed text-left type-meta">
          <thead><tr className="text-muted-foreground"><th scope="col" className="w-1/3 py-1 font-medium">通貨</th><th scope="col" className="px-1 font-medium">円/通貨</th>
            {[3, 12].map((offset, index) => <th key={offset} scope="col" className="px-1 font-medium">{offset}か月比{prior[index] && <span className="block type-meta">{prior[index].observed_at.slice(0, 7)}</span>}</th>)}</tr></thead>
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
