import { formatSignedChange } from '../lib/format'
import { tradeIndexScope, tradeMonthOrdinal } from '../lib/world-trade-presentation'
import { NumericText, SvgNumericContent } from './NumericText'
import { SourceReference } from './WorldEconomyCards'
import { CardDisclosureSummary } from './ui/card'

const INDEX_SERIES = [
  { key: 'value_index', yoy: 'value_yoy_percent', label: '金額指数', color: 'var(--chart-1)', dash: undefined },
  { key: 'quantity_index', yoy: 'quantity_yoy_percent', label: '数量指数', color: 'var(--chart-3)', dash: '5 3' },
  { key: 'price_index', yoy: 'price_yoy_percent', label: '価格指数', color: 'var(--primary-ink)', dash: '2 3' },
] as const

const indexNumber = new Intl.NumberFormat('ja-JP', { minimumFractionDigits: 1, maximumFractionDigits: 1 })
type IndexScope = NonNullable<ReturnType<typeof tradeIndexScope>>

function monthLabel(ordinal: number) {
  return `${Math.floor(ordinal / 12)}/${String(ordinal % 12 + 1).padStart(2, '0')}`
}

function IndexTrend({ scope }: { scope: IndexScope }) {
  const { points, start, end, low, high } = scope
  if (!points.some(row => INDEX_SERIES.some(metric => row[metric.key] !== null))) return null
  const xOrdinal = (ordinal: number) => 38 + 290 * (ordinal - start) / (end - start)
  const x = (period: string) => xOrdinal(tradeMonthOrdinal(period))
  const y = (value: number) => 10 + 86 * (high - value) / (high - low)
  const ticks = [...new Set([low, 100, high])].sort((a, b) => a - b)
  const hasProvisional = points.some(row => row.observation_status === 'provisional' && INDEX_SERIES.some(metric => row[metric.key] !== null))
  return <figure className="grid min-w-0 gap-1">
    <figcaption className="flex items-center justify-between gap-2 type-meta text-muted-foreground">
      <span>指数の推移（同一受領版）</span>{hasProvisional && <span>○ 速報値</span>}
    </figcaption>
    <svg role="img" aria-label={'貿易指数の12か月推移（2020年=100、金額・数量・価格）' + (hasProvisional ? '、白抜きは速報値' : '')} viewBox="0 0 340 116" className="h-auto w-full overflow-visible">
      {ticks.map(value => <g key={value}>
        <line x1={38} x2={328} y1={y(value)} y2={y(value)} className={value === 100 ? 'stroke-border-strong' : 'stroke-border'} strokeDasharray={value === 100 ? '3 2' : undefined} />
        <text x={32} y={y(value) + 4} textAnchor="end" className="type-meta type-numeric fill-muted-foreground"><SvgNumericContent text={String(value)} /></text>
      </g>)}
      {INDEX_SERIES.map(metric => {
        let previous: number | null = null
        const path = points.flatMap(row => {
          const value = row[metric.key]
          if (value === null) { previous = null; return [] }
          const ordinal = tradeMonthOrdinal(row.period_start)
          const command = previous !== null && ordinal === previous + 1 ? 'L' : 'M'
          previous = ordinal
          return [`${command}${x(row.period_start)} ${y(value)}`]
        }).join(' ')
        return <g key={metric.key}>
          <path data-index-series={metric.key} d={path} fill="none" stroke={metric.color} strokeDasharray={metric.dash} strokeWidth={2} strokeLinejoin="round" />
          {points.map(row => {
            const value = row[metric.key]
            if (value === null) return null
            const provisional = row.observation_status === 'provisional'
            return <circle key={row.period_start} data-index-status={row.observation_status} cx={x(row.period_start)} cy={y(value)} r={provisional ? 3 : 2} stroke={metric.color} strokeWidth={1.5} fill={provisional ? 'var(--surface)' : metric.color}>
              <title>{`${monthLabel(tradeMonthOrdinal(row.period_start))} ${metric.label}：${indexNumber.format(value)}${provisional ? '（速報値）' : ''}`}</title>
            </circle>
          })}
        </g>
      })}
      <text x={38} y={113} className="type-meta fill-muted-foreground">{monthLabel(start)}</text>
      <text x={xOrdinal(start + 6)} y={113} textAnchor="middle" className="type-meta fill-muted-foreground">{monthLabel(start + 6)}</text>
      <text x={328} y={113} textAnchor="end" className="type-meta fill-muted-foreground">{monthLabel(end)}</text>
    </svg>
  </figure>
}

export function WorldTradeIndexPanel({ scope }: { scope: IndexScope }) {
  const { latest } = scope
  const month = latest.period_start.slice(0, 4) + '年' + Number(latest.period_start.slice(5, 7)) + '月'
  return <section className="grid min-w-0 gap-3 border-t pt-3" aria-label="日本税関の貿易指数">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <h3 className="type-heading">貿易指数 <span className="type-meta text-muted-foreground">（2020年=100）</span></h3>
      <p className="type-meta text-muted-foreground">{month} · {latest.observation_status === 'provisional' ? '速報値' : '原表記載'}</p>
    </div>
    <dl className="grid grid-cols-3 gap-2">
      {INDEX_SERIES.map(metric => {
        const level = latest[metric.key]
        const yoy = latest[metric.yoy]
        return <div className="grid min-w-0 gap-1" key={metric.key}>
          <dt className="flex items-center gap-1 type-meta text-muted-foreground"><svg aria-hidden="true" className="h-2 w-4 shrink-0" viewBox="0 0 16 8"><path d="M0 4H16" stroke={metric.color} strokeDasharray={metric.dash} strokeWidth={2} /></svg>{metric.label}</dt>
          <dd className="type-heading">{level === null ? <span className="type-body text-muted-foreground">未確認</span> : <NumericText text={indexNumber.format(level)} />}</dd>
          <dd className="grid gap-0.5"><span className="type-meta text-muted-foreground">前年同月比</span>{yoy === null ? <span className="type-meta text-muted-foreground">比較率なし</span> : <NumericText className="type-body font-medium" text={formatSignedChange(yoy)} />}</dd>
        </div>
      })}
    </dl>
    <IndexTrend scope={scope} />
    <details className="type-body"><CardDisclosureSummary>指数の出典・定義</CardDisclosureSummary>
      <div className="mt-2 grid gap-1">
        <p className="type-meta text-muted-foreground">税関の共通基準年2020年の公式指数です。価格指数は品目別の単価や物価、為替寄与、企業の売上・利益ではありません。速報マークのない値を確定値とはみなしません。欠測月・欠測値は線をつなぎません。同方向・全収録取引先で同じ目盛りです。</p>
        <p className="type-meta text-muted-foreground">指数の公表 <time dateTime={latest.published_on}>{latest.published_on}</time> · 原表の取引先 {latest.partner_label}</p>
        <SourceReference receipt={latest.receipt} />
        <p className="type-meta text-muted-foreground report-prose">{latest.definition}</p>
      </div>
    </details>
  </section>
}
