import { useState } from 'react'

import type { WorldTradeIndex, WorldTradeObservation } from '../api/types'
import { formatGroupedDecimal, formatPct, formatSignedChange } from '../lib/format'
import { cn } from '../lib/utils'
import { TRADE_PARTNERS, tradeCommodityLabel, tradeQuantityUnit, tradeScope, tradeIndexScope, type TradeDirection } from '../lib/world-trade-presentation'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { SourceReference } from './WorldEconomyCards'
import { WorldTradeIndexPanel } from './WorldTradeIndexPanel'
import { CardDisclosureSummary } from './ui/card'

const DIRECTIONS = { export: '日本から輸出', import: '日本への輸入' } as const
const EDITIONS = { detailed: '詳細値', provisional: '速報値', fixed: '確定値', revised: '改訂値' } as const

function Amount({ value, unit, quantity = false }: { value: number | null, unit: string | null, quantity?: boolean }) {
  if (value === null) return <span className="type-meta text-muted-foreground">{quantity && unit === null ? '対象外' : '該当数値なし'}</span>
  return <><NumericText text={formatGroupedDecimal(String(value))} />{unit && <span className="type-meta"> {unit}</span>}{value === 0 && <span className="type-meta text-muted-foreground">（原表0・単位未満含む）</span>}</>
}

function Rate({ value }: { value: number | null }) {
  return value === null ? <span className="type-meta text-muted-foreground">比較率なし</span> : <NumericText text={formatSignedChange(value)} />
}

function TradeChange({ label, amount, unit, rate, extent, quantity }: {
  label: string, amount: number | null, unit: string | null, rate: number | null, extent: number, quantity?: boolean,
}) {
  return <div className="grid min-w-0 gap-1">
    <span className="type-meta text-muted-foreground">{label}</span>
    <span className="type-body wrap-anywhere"><Amount value={amount} unit={unit} quantity={quantity} /></span>
    <span className="type-heading"><Rate value={rate} /></span>
    {rate === null ? <span aria-hidden="true" className="h-2" /> : <svg aria-hidden="true" className="h-2 w-full" preserveAspectRatio="none" viewBox="0 0 100 12">
      <path className="stroke-border" d="M0 6h100" strokeWidth="1.5" />
      {rate !== 0 && <line x1={50} x2={50 + 50 * rate / extent} y1={6} y2={6} stroke={rate > 0 ? 'var(--chart-1)' : 'var(--loss)'} strokeWidth={6} />}
      <path className="stroke-foreground" d="M50 0v12" vectorEffect="non-scaling-stroke" />
    </svg>}
  </div>
}

function TradeSource({ rows }: { rows: readonly WorldTradeObservation[] }) {
  const releases = [...new Map(rows.map(row => [[row.receipt.source_id, row.receipt.request_key, row.receipt.body_sha256, row.receipt.received_at,
    row.published_on, row.edition_status].join(':'), row])).values()]
  return <details className="type-body"><CardDisclosureSummary>原表・定義</CardDisclosureSummary>
    <div className="mt-2 grid gap-2">
      {releases.map(row => <div key={[row.receipt.source_id, row.receipt.request_key, row.receipt.body_sha256, row.receipt.received_at, row.published_on, row.edition_status].join(':')} className="grid gap-1">
        <p className="type-meta text-muted-foreground">税関貿易統計 · 公表 <time dateTime={row.published_on}>{row.published_on}</time> · {EDITIONS[row.edition_status]} · {row.value_basis}</p>
        <SourceReference receipt={row.receipt} />
      </div>)}
      <p className="type-meta text-muted-foreground">原表の取引先：{rows[0]?.partner_label}</p>
      <ul className="grid gap-1 type-meta text-muted-foreground">{rows.map(row => <li key={row.commodity_id}>{tradeCommodityLabel(row)}：{row.commodity_label}{row.quantity_unit && '（数量単位 ' + row.quantity_unit + '）'}</li>)}</ul>
      {Array.from(new Set(rows.map(row => row.definition))).map(text => <p className="type-meta text-muted-foreground report-prose" key={text}>{text}</p>)}
    </div>
  </details>
}

export function WorldTradeRows({ scope, direction, indexScope }: { scope: NonNullable<ReturnType<typeof tradeScope>>, direction: TradeDirection, indexScope?: ReturnType<typeof tradeIndexScope> }) {
  const { selected, extent } = scope
  const total = selected.find(row => row.commodity_id === 'total')
  const commodities = selected.filter(row => row.commodity_id !== 'total')
  return <>
    {selected.length === 0 && <p className="type-body text-muted-foreground" role="status">この期間・方向の品目別貿易資料は未収録です。</p>}
    {total && <div className="flex items-end justify-between gap-3 rounded-lg bg-surface-subtle p-3">
      <div className="min-w-0"><p className="type-meta text-muted-foreground">{direction === 'export' ? '輸出額合計' : '輸入額合計'}</p><p className="type-heading wrap-anywhere"><Amount value={total.value_million_jpy} unit="百万円" /></p></div>
      <div className="shrink-0 text-right"><p className="type-meta text-muted-foreground">前年同月比</p><p className="type-heading"><Rate value={total.value_yoy_percent} /></p></div>
    </div>}
    {indexScope && <WorldTradeIndexPanel scope={indexScope} />}
    {commodities.length > 0 && <>
      <p className="type-meta text-muted-foreground">品目別の金額・数量と前年比 · 0中心（±<NumericText text={formatPct(extent)} />共通）</p>
      <ul className="grid min-w-0 divide-y">{commodities.map(row => <li key={row.commodity_id} className="grid min-w-0 gap-2 py-3 first:pt-0 last:pb-0">
        <p className="type-heading">{tradeCommodityLabel(row)}</p>
        <div className="grid min-w-0 grid-cols-2 gap-3">
          <TradeChange label="金額" amount={row.value_million_jpy} unit="百万円" rate={row.value_yoy_percent} extent={extent} />
          <TradeChange label="数量" amount={row.quantity} unit={tradeQuantityUnit(row)} rate={row.quantity_yoy_percent} extent={extent} quantity />
        </div>
      </li>)}</ul>
    </>}
    {selected.length > 0 && <TradeSource rows={selected} />}
  </>
}

export function WorldTradeCard({ trade, indices, areaId }: { trade?: readonly WorldTradeObservation[], indices?: readonly WorldTradeIndex[], areaId: string }) {
  const [direction, selectDirection] = useState<TradeDirection>('export')
  const [partnerChoice, selectPartner] = useState<WorldTradeObservation['partner_code']>('WORLD')
  const scope = tradeScope(trade ?? [], areaId, partnerChoice, direction)
  if (scope === null) return null
  const { month, partner, partners, selected } = scope
  const indexScope = tradeIndexScope(indices ?? [], partner, direction)
  const statuses = [...new Set(selected.map(row => EDITIONS[row.edition_status]))]
  const basis = selected[0]?.value_basis
  const monthLabel = month.slice(0, 4) + '年' + Number(month.slice(5, 7)) + '月'
  return <SectionCard title={areaId === 'JP' ? '日本の貿易' : `日本と${TRADE_PARTNERS[partner]}の貿易`}
    description={<span>品目別 {monthLabel}{statuses.length > 0 && ' · ' + statuses.join('・')}{basis && '（' + basis + '）'}</span>}
    hint={<div className="grid gap-2">
      <p>品目別の実取引は日本税関の主要品目です。輸出は仕向地向け本船渡し価格（FOB）、輸入は原産地から運賃・保険込み価格（CIF）。金額は原表の名目百万円、数量は原単位、前年比は原表の同月比較（非季調）です。国全体や企業の売上・利益、単価や為替の効果を示しません。</p>
      <p>取引先・品目の区分には重複（自動車と乗用車など）があるため合算しません。EUの集計はユーロ圏ではありません。原表の0には表示単位未満を含み、欠測・比較不能は0として描きません。棒は前年同月比の0を中心とした同方向・全収録取引先の共通目盛りです。</p>
    </div>} padded>
    <div className="grid min-w-0 gap-3">
      {areaId === 'JP' && <label className="flex items-center gap-2 type-meta text-muted-foreground">取引先<select aria-label="日本の貿易の取引先" value={partner} onChange={event => selectPartner(event.target.value as WorldTradeObservation['partner_code'])} className="min-h-11 min-w-0 flex-1 rounded-lg border bg-surface px-2 type-body text-foreground focus-visible:outline-2 focus-visible:outline-ring">{partners.map(id => <option key={id} value={id}>{TRADE_PARTNERS[id]}</option>)}</select></label>}
      <div className="grid grid-cols-2 gap-1" role="group" aria-label="日本の貿易方向">
        {(Object.keys(DIRECTIONS) as TradeDirection[]).map(id => <button key={id} type="button" aria-pressed={direction === id} onClick={() => selectDirection(id)} className={cn('route-choice min-h-11 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring', direction === id && 'bg-selection text-foreground font-semibold')}>{DIRECTIONS[id]}</button>)}
      </div>
      <WorldTradeRows scope={scope} direction={direction} indexScope={indexScope} />
    </div>
  </SectionCard>
}
