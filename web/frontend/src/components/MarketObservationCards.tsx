import type { ExistingHousingSeriesId, HousingStartsPeriod, MarketObservation, MarketPoint, MarketSeries, MarketSeriesId, MarketSeriesUnit, RenovationOrdersSeriesId, UsBankDelinquencyObservation } from '../api/types'
import { formatGroupedDecimal, formatJstDateTime, formatPct, formatSignedChange } from '../lib/format'
import { cn } from '../lib/utils'
import { NumericText, SvgNumericContent } from './NumericText'
import { SectionCard } from './SectionCard'

const indexNumber = new Intl.NumberFormat('ja-JP', { minimumFractionDigits: 1, maximumFractionDigits: 1 })
const monthOrdinal = (value: string) => Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7)) - 1
const monthFromOrdinal = (value: number) => String(Math.floor(value / 12)) + "/" + String(value % 12 + 1).padStart(2, "0")
const monthLabel = (value: string) => value.slice(0, 7).replace('-', '/')
const quarterLabel = (value: string) => {
  const month = Number(value.slice(5, 7))
  return `${value.slice(0, 4)}年${month}〜${month + 2}月`
}
const latest = (series: MarketSeries) => series.points.at(-1)
const sourceLabels: Record<MarketSeriesId, string> = {
  'jp.real_consumption': '日本銀行・消費活動指数',
  'jp.policy_rate': '日本銀行・無担保コールO/N実効金利',
  'jp.10y': '財務省・10年国債金利',
  'estat-dashboard-cti-household-real-2025': '総務省・CTIミクロ',
  'jp.consumer_confidence': '内閣府・消費動向調査',
  'jp.real_wage_index': '厚生労働省・毎月勤労統計',
  'jp.unemployment': '総務省・労働力調査',
  'us.fed_funds.lower': 'FRB・FF目標レンジ下限',
  'us.fed_funds.upper': 'FRB・FF目標レンジ上限',
  'us.10y': 'FRB・10年国債利回り',
  'credit.us_hy_oas': 'ICE BofA・ハイイールドOAS（FRED）',
  'credit.us_ccc_oas': 'ICE BofA・CCC以下OAS（FRED）',
  'usd_jpy': 'ECB・参考為替レート',
}
const seriesFor = (observation: MarketObservation, id: MarketSeriesId) => observation.series.find(series => series.series_id === id)!
const sourceReceipt = (item: MarketSeries) => {
  const point = latest(item)
  return point && <p key={item.series_id}>{sourceLabels[item.series_id]}：最新観測の保存受領 <time dateTime={point.received_at}>{formatJstDateTime(point.received_at)}</time></p>
}

function LineChart({ series, name, unit, baseMonth, quarterly = false }: {
  series: { series_id: string, points: MarketPoint[], collection_checked_at?: string | null }[], name: string,
  unit: MarketSeriesUnit, baseMonth?: string, quarterly?: boolean,
}) {
  // Rebase only the drawing; MarketPoint remains the original published observation.
  const plotted = series.map(item => {
    const base = baseMonth ? item.points.find(point => point.observed_at === baseMonth)?.value : 100
    return { item, points: base && base > 0 ? item.points.filter(point => !baseMonth || point.observed_at >= baseMonth)
      .map(point => ({ point, value: baseMonth ? 100 * point.value / base : point.value })) : [] }
  })
  const points = plotted.flatMap(item => item.points)
  if (!points.length) return null
  const dates = points.map(({ point }) => point.observed_at).sort()
  const end = monthOrdinal(dates.at(-1)!)
  const first = baseMonth ? monthOrdinal(baseMonth) : end - (quarterly ? 21 : 11)
  const periodLabel = (ordinal: number) => quarterly
    ? `${Math.floor(ordinal / 12)} Q${Math.floor((ordinal % 12) / 3) + 1}`
    : monthFromOrdinal(ordinal)
  const values = points.map(point => point.value)
  // Same units share one scale. The index's base 100 and rate zero orient the
  // actual movements without magnifying a small change or signalling a verdict.
  const step = unit === 'percent' ? 1 : 5
  const extent = unit === 'index' ? [...values, 100] : unit === 'percent' ? [...values, 0] : values
  const low = Math.floor(Math.min(...extent) / step) * step
  const high = Math.max(low + step, Math.ceil(Math.max(...extent) / step) * step)
  const x = (point: MarketPoint) => 42 + 275 * (monthOrdinal(point.observed_at) - first) / Math.max(1, end - first)
  const y = (value: number) => 8 + 64 * (high - value) / (high - low)
  const tick = (value: number) => unit === 'percent' ? formatPct(value) : String(value)
  return <figure className="grid min-w-0 gap-1">
    <svg role="img" aria-label={name} viewBox="0 0 329 90" className="block h-auto w-full overflow-visible">
      {[low, high].map(value => <g key={value}>
        <line x1={42} x2={317} y1={8 + 64 * (high - value) / (high - low)} y2={8 + 64 * (high - value) / (high - low)} className="stroke-border" />
        <text x={36} y={12 + 64 * (high - value) / (high - low)} textAnchor="end" className={cn('type-meta fill-muted-foreground', unit === 'percent' && 'type-numeric')}><SvgNumericContent text={tick(value)} /></text>
      </g>)}
      {plotted.map(({ item, points }, index) => {
        const segments = points.map(({ point, value }, position) => {
          const previous = points[position - 1]?.point
          return previous && monthOrdinal(point.observed_at) - monthOrdinal(previous.observed_at) === (quarterly ? 3 : 1)
            && (!quarterly || item.collection_checked_at != null || point.received_at === previous.received_at)
            ? `L${x(point)} ${y(value)}` : `M${x(point)} ${y(value)}`
        }).join(' ')
        const color = index === 0 ? 'stroke-chart-1' : 'stroke-chart-3'
        return <g key={item.series_id}>
          <path d={segments} className={`${color} fill-none`} strokeWidth={2} strokeLinejoin="round" />
          {points.map(({ point, value }) => <circle key={point.observed_at} cx={x(point)} cy={y(value)} r={2.5} className={`${color} fill-surface`} strokeWidth={1.4}>
            <title>{`${quarterly ? quarterLabel(point.observed_at) : point.observed_at}：${unit === 'percent' ? formatPct(value) : indexNumber.format(value)}${baseMonth ? `（原指数 ${indexNumber.format(point.value)}）` : ''}`}</title>
          </circle>)}
        </g>
      })}
      <text x={42} y={87} className="type-meta fill-muted-foreground">{periodLabel(first)}</text>
      <text x={317} y={87} textAnchor="end" className="type-meta fill-muted-foreground">{quarterly ? periodLabel(end) : monthLabel(dates.at(-1)!)}</text>
    </svg>
  </figure>
}

function Value({ label, series, rate = false, daily = false, color }: { label: string, series: MarketSeries, rate?: boolean, daily?: boolean, color?: string }) {
  const point = latest(series)
  return <div className="grid min-w-0 gap-0.5">
    <p className="flex items-center gap-1.5 type-meta text-muted-foreground">{color && <span aria-hidden="true" className={`h-0.5 w-4 shrink-0 rounded-full ${color}`} />}{label}</p>
    {point ? <>
      <NumericText className="type-heading" text={rate ? formatPct(point.value) : indexNumber.format(point.value)} />
      <time className="type-meta text-muted-foreground" dateTime={point.observed_at}>{daily ? point.observed_at : monthLabel(point.observed_at)}</time>
    </> : <span className="type-body text-muted-foreground">未観測</span>}
  </div>
}

function Consumption({ activity, comparison }: { activity: MarketSeries, comparison: MarketObservation['household_consumption'] }) {
  if (!comparison) return <div className="grid min-w-0 gap-2 pb-3">
    <div className="flex items-start justify-between gap-3"><h3 className="type-heading">実質消費活動指数</h3><div className="text-right"><Value label="2020年＝100" series={activity} /></div></div>
    <LineChart series={[activity]} name="実質消費活動指数の観測推移" unit="index" />
  </div>
  const { household, common_base_month: base, recent_change: change } = comparison
  const legends = [
    { label: '消費活動', color: 'bg-chart-1', rate: change?.activity_pct },
    { label: '世帯消費', color: 'bg-chart-3', rate: change?.household_pct },
  ]
  return <div className="grid min-w-0 gap-2 pb-3">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3"><h3 className="type-heading">実質消費の動向</h3><span className="type-meta text-muted-foreground"><time dateTime={base}>{monthLabel(base)}</time>＝100（共通起点）</span></div>
    {change && <p className="type-meta text-muted-foreground"><time dateTime={change.period_start}>{monthLabel(change.period_start)}</time>〜<time dateTime={change.period_end}>{change.period_start.slice(0, 4) === change.period_end.slice(0, 4) ? change.period_end.slice(5, 7) : monthLabel(change.period_end)}</time> 前3か月比</p>}
    <div className="grid grid-cols-2 gap-3">{legends.map(item => <div key={item.label} className="grid gap-0.5 min-w-0">
      <p className="flex items-center gap-1.5 type-meta text-muted-foreground"><span aria-hidden="true" className={`h-0.5 w-4 shrink-0 rounded-full ${item.color}`} />{item.label}</p>
      {item.rate !== undefined && <NumericText className="type-heading" text={formatPct(item.rate, { sign: true })} />}
    </div>)}</div>
    <LineChart series={[activity, household]} name="消費活動と世帯消費の共通起点の観測推移" unit="index" baseMonth={base} />
  </div>
}

function Housing({ observation }: { observation: MarketObservation['housing_starts'] }) {
  if (!observation) return null
  const { latest: current, previous_year: previous, year_on_year_pct: yoy } = observation
  const high = Math.max(1, current.total_dwellings, previous?.total_dwellings ?? 0)
  return <div className="grid min-w-0 gap-2">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <div><h3 className="type-heading">住宅着工</h3><span className="type-meta text-muted-foreground">直近3か月・全国新設戸数</span></div>
      {yoy !== null && <div className="text-right type-meta text-muted-foreground">前年同期比 <NumericText className="type-heading text-foreground" text={formatPct(yoy, { sign: true })} /></div>}
    </div>
    <figure className="grid gap-2" aria-label={previous ? '住宅着工戸数の直近3か月と前年同期比較' : '住宅着工戸数の直近3か月合計'}>
      {[previous, current].filter((period): period is HousingStartsPeriod => period !== null).map(period => {
        const start = period.months[0].observed_at
        const end = period.months[2].observed_at
        return <div key={start} className="grid grid-cols-[6.5rem_minmax(0,1fr)_auto] items-center gap-2 type-meta">
          <span className="text-muted-foreground"><time dateTime={start}>{monthLabel(start)}</time>〜<time dateTime={end}>{start.slice(0, 4) === end.slice(0, 4) ? end.slice(5, 7) : monthLabel(end)}</time></span>
          <div aria-hidden="true" className="h-2 overflow-hidden rounded-full bg-surface-subtle"><div className={`h-full rounded-full ${period === current ? 'bg-chart-1' : 'bg-muted-foreground'}`} style={{ width: `${100 * period.total_dwellings / high}%` }} /></div>
          <span><NumericText className={period === current ? "font-medium text-foreground" : ""} text={formatGroupedDecimal(String(period.total_dwellings))} /> 戸</span>
        </div>
      })}
    </figure>
  </div>
}

const HOUSING_VOLUME_LABELS = {
  national_total: '全国・全体',
  national_condominium_ge30: '全国・マンション（30㎡以上）',
  south_kanto_condominium_ge30: '南関東圏・マンション（30㎡以上）',
} as const satisfies Record<ExistingHousingSeriesId, string>

function ExistingHousingVolume({ observation }: { observation: NonNullable<MarketObservation['existing_housing_volume']> }) {
  const points = observation.series.find(item => item.latest !== null)?.latest
  if (!points) return null
  const start = points[0].observed_at
  const end = points[2].observed_at
  return <div className="grid min-w-0 gap-2">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <div className="grid gap-0.5">
        <h3 className="type-heading">既存住宅取引量</h3>
        <span className="type-meta text-muted-foreground"><time dateTime={start}>{monthLabel(start)}</time>〜<time dateTime={end}>{start.slice(0, 4) === end.slice(0, 4) ? end.slice(5, 7) : monthLabel(end)}</time></span>
      </div>
      <span className="type-meta text-muted-foreground">前年同期比</span>
    </div>
    <dl className="grid gap-1">
      {observation.series.map(item => <div key={item.series_id} className="flex min-w-0 items-baseline justify-between gap-x-3 type-meta">
        <dt className="min-w-0 text-muted-foreground">{HOUSING_VOLUME_LABELS[item.series_id]}</dt>
        <dd className="shrink-0 text-right">{item.latest === null ? <span>未観測</span> : item.year_on_year_pct === null ? <span>未確認</span> : <NumericText className="type-heading text-foreground" text={formatPct(item.year_on_year_pct, { sign: true })} />}</dd>
      </div>)}
    </dl>
  </div>
}

const RENOVATION_LABELS = {
  'estat-renovation-orders-housing-association-remodeling': '住宅・管理組合：改装・改修',
  'estat-renovation-orders-housing-association-repair': '住宅・管理組合：維持・修理',
  'estat-renovation-orders-nonhousing-private-remodeling': '非住宅・民間企業等：改装・改修',
  'estat-renovation-orders-nonhousing-private-repair': '非住宅・民間企業等：維持・修理',
} as const satisfies Record<RenovationOrdersSeriesId, string>

function RenovationOrders({ observation }: { observation: NonNullable<MarketObservation['renovation_orders']> }) {
  return <div className="grid min-w-0 gap-2">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <div className="grid gap-0.5">
        <h3 className="type-heading">リフォーム・修繕受注額</h3>
        <time className="type-meta text-muted-foreground" dateTime={observation.latest_quarter}>{quarterLabel(observation.latest_quarter)}</time>
      </div>
      <span className="type-meta text-muted-foreground">前年同期比</span>
    </div>
    <dl className="grid gap-2">
      {observation.series.map(item => <div key={item.series_id} className="flex min-w-0 items-baseline justify-between gap-x-2 type-meta">
        <dt className="min-w-0 text-muted-foreground">{RENOVATION_LABELS[item.series_id]}</dt>
        {item.latest ? <dd className="flex shrink-0 items-baseline gap-2 text-right">
          <span className="text-muted-foreground"><NumericText text={formatGroupedDecimal(String(item.latest.value))} />億円</span>
          <span className="min-w-[4.5rem]">{item.year_on_year_pct === null ? '未確認' : <NumericText className="type-heading text-foreground" text={formatPct(item.year_on_year_pct, { sign: true })} />}</span>
        </dd> : <dd className="shrink-0 text-muted-foreground">未観測</dd>}
      </div>)}
    </dl>
  </div>
}

function ResidentialPrice({ observation }: { observation: NonNullable<MarketObservation['residential_price']> }) {
  const { latest: point, year_on_year_pct: yoy } = observation
  return <div className="flex flex-wrap items-baseline justify-between gap-x-3">
    <div className="grid gap-0.5">
      <h3 className="type-heading">住宅価格（全国・名目）</h3>
      <time className="type-meta text-muted-foreground" dateTime={point.observed_at}>{quarterLabel(point.observed_at)}</time>
    </div>
    <div className="text-right type-meta text-muted-foreground">
      {yoy === null ? '指数' : '前年同期比'} <NumericText className="type-heading text-foreground" text={yoy === null ? indexNumber.format(point.value) : formatPct(yoy, { sign: true })} />
    </div>
  </div>
}

function NewLoanRate({ observation }: { observation: NonNullable<MarketObservation['new_long_term_loan_rate']> }) {
  const { latest: point, year_on_year_pp: difference } = observation
  return <div className="flex flex-wrap items-baseline justify-between gap-x-3">
    <div className="grid gap-0.5">
      <h3 className="type-heading">国内銀行の新規長期貸出</h3>
      <time className="type-meta text-muted-foreground" dateTime={point.observed_at}>{monthLabel(point.observed_at)}</time>
    </div>
    <div className="text-right">
      <NumericText className="type-heading" text={formatPct(point.value)} />
      {difference !== null && <p className="type-meta text-muted-foreground">前年同月差 <NumericText text={formatPct(difference, { sign: true }).replace('%', '')} />ポイント</p>}
    </div>
  </div>
}

function WagePurchasingPower({ observation }: { observation: NonNullable<MarketObservation['wage_purchasing_power']> }) {
  return <div className="grid gap-2 min-w-0">
    <div className="flex flex-wrap items-baseline justify-between gap-x-2">
      <h4 className="type-heading">賃金・購買力</h4>
      <time className="type-meta text-muted-foreground" dateTime={observation.period_month}>{monthLabel(observation.period_month)}</time>
    </div>
    <dl className="grid grid-cols-2 gap-3">{([
      ['名目賃金', observation.nominal_latest, observation.nominal_yoy_pct],
      ['実質賃金', observation.real_latest, observation.real_yoy_pct],
    ] as const).map(([label, point, change]) => <div key={label} className="grid gap-0.5">
      <dt className="type-meta text-muted-foreground">{label}・前年同月比</dt>
      <dd>{change === null ? <span className="type-meta text-muted-foreground">未比較</span> : <NumericText className="type-heading" text={formatSignedChange(change)} />}</dd>
      <dd className="type-meta text-muted-foreground">原指数 <NumericText text={indexNumber.format(point.value)} /></dd>
    </div>)}</dl>
    {observation.recent_real_change && <div className="flex flex-wrap items-baseline justify-between gap-x-2 type-meta text-muted-foreground">
      <span>実質賃金 {monthLabel(observation.recent_real_change.period_start)}〜{observation.recent_real_change.period_start.slice(0,4) === observation.recent_real_change.period_end.slice(0,4) ? observation.recent_real_change.period_end.slice(5,7) : monthLabel(observation.recent_real_change.period_end)} 前3か月比</span>
      <NumericText className="type-heading text-foreground" text={formatSignedChange(observation.recent_real_change.change_pct)} />
    </div>}
  </div>
}

type CapitalGoodsOrder = NonNullable<MarketObservation['capital_goods_orders']>[number]
function CapitalOrders({ row }: { row: CapitalGoodsOrder }) {
  const jp = row.series_id === 'jp.machinery_orders'
  return <div className="grid min-w-0 gap-2 pb-3">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <h3 className="type-heading">設備投資の先行材料・{jp ? '機械受注' : '資本財受注'}</h3>
      {row.latest && <time className="type-meta text-muted-foreground" dateTime={row.latest.observed_at}>{monthLabel(row.latest.observed_at)}</time>}
    </div>
    <p className="type-meta text-muted-foreground">{jp ? '民需（船舶・電力を除く）' : '非国防資本財（航空機を除く）'} · 名目・季調済み</p>
    {!row.latest ? <p className="type-meta text-muted-foreground">未観測</p> : <>
      <dl className="grid grid-cols-2 gap-3">{([['前月比', row.month_on_month_pct], ['前年同月比', row.year_on_year_pct]] as const).map(([label, value]) => <div key={label} className="grid gap-0.5">
        <dt className="type-meta text-muted-foreground">{label}</dt>
        <dd>{value === null ? <span className="type-meta text-muted-foreground">未比較</span> : <NumericText className="type-heading" text={formatSignedChange(value)} />}</dd>
      </div>)}</dl>
      <p className="type-meta text-muted-foreground">受注額 <NumericText text={formatGroupedDecimal(String(row.latest.value))} /> {jp ? '百万円' : '百万ドル'}</p>
    </>}
  </div>
}

function CapitalOrdersEvidence({ row }: { row: CapitalGoodsOrder }) {
  const jp = row.series_id === 'jp.machinery_orders'
  return <p>{jp ? '内閣府・機械受注統計（e-Stat）' : <>米商務省国勢調査局・<a className="underline" href="https://fred.stlouisfed.org/series/NEWORDER" target="_blank" rel="noreferrer">非国防資本財受注（FRED NEWORDER）</a></>}：{jp ? '民需（船舶・電力を除く）' : '航空機を除く非国防資本財'}の名目・季調済み月次受注額です。対象・通貨の異なる二系列の水準は比較しません。完成・出荷、設備投資実績や個社受注とは異なります。比較月がない場合は補いません。
    {row.latest && <> 最新保存受領 <time dateTime={row.latest.received_at}>{formatJstDateTime(row.latest.received_at)}</time>{row.latest.checked_at && <>、同一原本の確認 <time dateTime={row.latest.checked_at}>{formatJstDateTime(row.latest.checked_at)}</time></>}。</>}
  </p>
}

type CreditCondition = NonNullable<MarketObservation['credit_conditions']>['series'][number]
type CreditConditions = NonNullable<MarketObservation['credit_conditions']>
const CREDIT_LABELS = {
  'boj-stock-short-loan-rate': '貸出残高・短期',
  'boj-stock-long-loan-rate': '貸出残高・長期',
  'boj-tankan-sme-funding-position': '資金繰りDI（楽−苦）',
  'boj-tankan-sme-lending-attitude': '貸出態度DI（緩い−厳しい）',
  'fred-drtscilm': '銀行の融資基準厳格化DI',
} as const satisfies Record<CreditCondition['series_id'], string>

function CreditValue({ row }: { row: CreditCondition }) {
  const point = row.latest
  return <div className="grid min-w-0 gap-0.5">
    <dt className="type-meta text-muted-foreground">{CREDIT_LABELS[row.series_id]}</dt>
    <dd>{point ? <NumericText className="type-heading" text={row.unit === 'annual_percent' ? formatPct(point.value) : formatSignedChange(point.value, 'pp')} /> : <span className="type-meta text-muted-foreground">未観測</span>}</dd>
    {point && <dd className="type-meta text-muted-foreground"><time dateTime={point.observed_at}>{monthLabel(point.observed_at)}</time>
      {row.change_pp !== null && <> · {row.comparison_months === 3 ? '前回差' : '前年差'} <NumericText text={formatSignedChange(row.change_pp, 'pp')} /></>}
    </dd>}
  </div>
}

function JapanCredit({ observation }: { observation: CreditConditions }) {
  const stockRates = observation.series.filter(row => row.unit === 'annual_percent')
  const tankan = observation.series.filter(row => row.series_id.startsWith('boj-tankan-'))
  const common = observation.common_loan_rates
  return <>
    {stockRates.some(row => row.latest !== null) && <div className="grid gap-2 border-t pt-2">
      <h4 className="type-heading">国内銀行の貸出残高金利</h4>
      <dl className="grid grid-cols-2 gap-3">{stockRates.map(row => <CreditValue key={row.series_id} row={row} />)}</dl>
      {common && <div className="grid gap-2 rounded-lg bg-surface-subtle p-3">
        <div className="flex flex-wrap items-baseline justify-between gap-x-2">
          <span className="type-meta text-muted-foreground">同月比較 · <time dateTime={common.new_long_term.observed_at}>{monthLabel(common.new_long_term.observed_at)}</time></span>
          <span className="type-meta text-muted-foreground">新規長期−残高長期 <NumericText className="type-heading text-foreground" text={formatSignedChange(common.new_minus_stock_long_pp, 'pp')} /></span>
        </div>
        <dl className="grid grid-cols-3 gap-2 type-meta">{([
          ['新規長期', common.new_long_term], ['残高長期', common.stock_long_term], ['残高短期', common.stock_short_term],
        ] as const).map(([label, point]) => <div key={label} className="grid gap-0.5 min-w-0">
          <dt className="text-muted-foreground">{label}</dt>
          <dd>{point ? <NumericText className="type-body font-medium" text={formatPct(point.value)} /> : <span className="text-muted-foreground">未観測</span>}</dd>
        </div>)}</dl>
      </div>}
    </div>}
    {tankan.some(row => row.latest !== null) && <div className="grid gap-2 border-t pt-2">
      <h4 className="type-heading">中小企業の資金調達（日銀短観）</h4>
      <dl className="grid grid-cols-2 gap-3">{tankan.map(row => <CreditValue key={row.series_id} row={row} />)}</dl>
    </div>}
  </>
}

function CreditSourceReceipts({ rows }: { rows: readonly CreditCondition[] }) {
  return <>{rows.map(row => row.latest && <p key={row.series_id}>
    {row.series_id === 'fred-drtscilm' ? 'FRB・SLOOS（FRED DRTSCILM）' : '日銀・' + CREDIT_LABELS[row.series_id]}：最新観測の保存受領 <time dateTime={row.latest.received_at}>{formatJstDateTime(row.latest.received_at)}</time>
    {row.collection_checked_at && <>、完全確認 <time dateTime={row.collection_checked_at}>{formatJstDateTime(row.collection_checked_at)}</time></>}
  </p>)}</>
}

const US_BANK_DELINQUENCY_LABELS = {
  'fred-drblacbs': '商工業向け貸出',
  'fred-drcclacbs': 'クレジットカード貸出',
} as const

export function UsBankDelinquencyCard({ observation }: { observation: UsBankDelinquencyObservation }) {
  return <SectionCard title="米国銀行貸出の延滞" hint={<div className="grid gap-2">
    <p>FRBの全商業銀行の季節調整済み四半期期末値。30日以上延滞して利息計上中の貸出と、利息非計上の貸出が、それぞれの貸出残高に占める割合です。商工業向け貸出（C&amp;I）は不動産貸出などを含む企業向け貸出全体ではなく、クレジットカードと母集団が異なります。</p>
    <p>前年同期差は同じ保存受領または同じ完全応答で確認された原値で計算し、表示時に丸めています。欠測・同じ版と確認できない期間は線をつなぎません。民間貸出全体・個社の信用リスクや将来の景気の予測ではありません。</p>
    {observation.series.map(item => {
      const point = item.points.at(-1)
      return point && <p key={item.series_id}>{US_BANK_DELINQUENCY_LABELS[item.series_id]}：最新観測の保存受領 <time dateTime={point.received_at}>{formatJstDateTime(point.received_at)}</time>。</p>
    })}
    <p>出典：<a className="underline" href="https://www.federalreserve.gov/releases/chargeoff/delallsa.htm" target="_blank" rel="noreferrer">FRB</a>・FRED（<a className="underline" href="https://fred.stlouisfed.org/series/DRBLACBS" target="_blank" rel="noreferrer">商工業向け</a>・<a className="underline" href="https://fred.stlouisfed.org/series/DRCCLACBS" target="_blank" rel="noreferrer">カード</a>）。保存受領は初回公表時刻ではありません。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-3">
      <div className="grid grid-cols-2 gap-3">
        {observation.series.map((item, index) => {
          const point = item.points.at(-1)
          return <div key={item.series_id} className="grid min-w-0 content-start gap-0.5">
            <p className="flex items-center gap-1.5 type-meta text-muted-foreground"><span aria-hidden="true" className={`h-0.5 w-4 shrink-0 rounded-full ${index === 0 ? 'bg-chart-1' : 'bg-chart-3'}`} />{US_BANK_DELINQUENCY_LABELS[item.series_id]}</p>
            {point ? <>
              <NumericText className="type-heading" text={formatPct(point.value)} />
              <time className="type-meta text-muted-foreground" dateTime={point.observed_at}>{quarterLabel(point.observed_at)}</time>
              {item.year_on_year_pp !== null && <p className="type-meta text-muted-foreground">前年同期差 <NumericText text={formatPct(item.year_on_year_pp, { sign: true }).replace('%', '')} />ポイント</p>}
            </> : <span className="type-body text-muted-foreground">未観測</span>}
          </div>
        })}
      </div>
      <LineChart series={observation.series} name="米国銀行貸出の延滞率の四半期推移" unit="percent" quarterly />
    </div>
  </SectionCard>
}

export function JapanMarketObservationCard({ observation }: { observation: MarketObservation }) {
  const consumption = seriesFor(observation, 'jp.real_consumption')
  const call = seriesFor(observation, 'jp.policy_rate')
  const jgb = seriesFor(observation, 'jp.10y')
  const confidence = seriesFor(observation, 'jp.consumer_confidence')
  const wages = seriesFor(observation, 'jp.real_wage_index')
  const unemployment = seriesFor(observation, 'jp.unemployment')
  const domesticSeries = [consumption, call, jgb, confidence, wages, unemployment]
  const hasRates = call.points.length > 0 || jgb.points.length > 0
  const { housing_starts: housing, existing_housing_volume: existingVolume, residential_price: property, new_long_term_loan_rate: loans, household_consumption: householdComparison, renovation_orders: renovation, credit_conditions: credit, wage_purchasing_power: wage } = observation
  const orders = observation.capital_goods_orders?.find(row => row.series_id === 'jp.machinery_orders')
  const jpCredit = credit?.series.filter(row => row.series_id !== 'fred-drtscilm')
  const hasCredit = jpCredit?.some(row => row.latest !== null) ?? false
  const householdLatest = householdComparison && latest(householdComparison.household)
  const existingVolumeVisible = existingVolume?.series.some(item => item.latest !== null) ?? false
  const housingReceipt = housing && [...housing.latest.months, ...(housing.previous_year?.months ?? [])]
    .reduce((latest, point) => Date.parse(point.received_at) > Date.parse(latest) ? point.received_at : latest, housing.latest.months[0].received_at)
  const renovationReceipt = renovation?.series.flatMap(item => [item.latest, item.previous_year])
    .flatMap(point => point ? [point.received_at] : [])
    .reduce((latest, receipt) => Date.parse(receipt) > Date.parse(latest) ? receipt : latest)
  if (!housing && !existingVolumeVisible && !property && !loans && !renovation && !hasCredit && !orders && domesticSeries.every(item => item.points.length === 0)) return null
  return <SectionCard title="国内景気の観測" description={<span className="type-meta">観測基準日 <time dateTime={observation.as_of}>{observation.as_of}</time></span>} hint={<div className="grid gap-2">
    <p>保存原典から作った固定観測です。観測期間・公表時期は系列ごとに異なり、基準日までの実績が揃うことや当時の公表版の再現を意味しません。景気悪化などの想定と実績を分け、これらの値は予測や買付判断ではありません。</p>
    <p>実質消費活動指数は旅行収支調整済・季節調整済（2020年＝100）で、家計調査の消費支出とは異なります。住宅着工は全国の新設戸数の確報・原数値を、最後に観測できた月までの連続3か月と前年同期で合計します。欠測は補わず、成約価格や中古住宅の取引量ではありません。</p>
    {existingVolume && <p>国交省の既存住宅販売量指数は、個人の取得登記に基づく既存住宅取引量の季調指数（2010年平均＝100）です。同じ公表版の最新連続3か月平均を前年同期平均と比べます。標本件数・取引価格・前期比ではなく、欠測は補いません。</p>}
    {renovation && <p>国交省・建築物リフォーム・リニューアル調査（e-Stat）の工事種類・発注者別の全国・名目・非季調の受注額です。同じ四半期の原数値（億円）を比較し、公表増減率と丸めにより異なる場合があります。標本調査の受注額で、完成工事高や企業の売上・長期傾向を示すものではありません。</p>}
    {householdComparison && <p>世帯消費動向指数（CTIミクロ）は総世帯一世帯当たりの実質消費支出・季調値（2025年＝100）です。世帯数の変化を含む総消費や供給側の消費活動指数とは異なります。図は最初の共通観測月を100とした変化で、異なる原指数の水準は比較しません。最新の共通終了月までの連続3か月平均と、その直前3か月平均を比較し、欠測は補いません。</p>}
    <p>無担保コールO/Nと10年国債利回りは月内の最終観測値です。最新月は途中までの場合があります。無担保コールO/Nは実効金利で、日銀の誘導目標そのものではありません。欠測値は補いません。</p>
    {property && <p>BIS住宅価格指数（FRED）は全国・名目・非季調（2010年＝100）の四半期値です。公表が遅れるため、表示された四半期の比較であり現在の価格ではありません。2008年第2四半期以降の同じ定義を使い、東京固有の価格や取引量とは区別します。</p>}
    {loans && <p>日銀の国内銀行・新規長期貸出約定平均金利は1年以上の円建て新規実行額による加重平均の年率です。書替を含み、企業・家計などが混在します。個社の借換条件、既存借入の適用金利とは異なり、観測済みの月だけを比較します。</p>}
    {hasCredit && <p>貸出残高金利は国内銀行の契約上の短期・長期別の年率で、残存期間別の個社借入金利ではありません。新規長期との金利差は同じ観測月だけを比較します。日銀短観の中小企業DIは資金繰り（楽−苦）・金融機関の貸出態度（緩い−厳しい）の回答割合の差で、貸出実績や承認率ではありません。</p>}
    <p>消費者態度指数は二人以上世帯の季節調整値。実質賃金は現金給与総額の季節調整指数で、失業率も季節調整値です。実消費と同じ量や同じ期間の観測ではありません。</p>
    {wage && <p>厚労省・毎月勤労統計（5人以上の事業所）の名目・公式実質現金給与総額の季調指数を、同じ観測月で比較します。実質は持家の帰属家賃を除く総合物価指数による公式値で、時給・家計可処分所得や総消費ではありません。実質の前3か月比は連続6か月の観測だけを用います。名目の保存受領 <time dateTime={wage.nominal_latest.received_at}>{formatJstDateTime(wage.nominal_latest.received_at)}</time>、実質の保存受領 <time dateTime={wage.real_latest.received_at}>{formatJstDateTime(wage.real_latest.received_at)}</time>。</p>}
    {domesticSeries.map((item) => {
      const point = latest(item)
      return point && <p key={item.series_id}>{sourceLabels[item.series_id]}：{item.series_id === 'jp.real_consumption' && householdComparison && <>原指数 {indexNumber.format(point.value)}（<time dateTime={point.observed_at}>{monthLabel(point.observed_at)}</time>）、</>}最新観測の保存受領 <time dateTime={point.received_at}>{formatJstDateTime(point.received_at)}</time></p>
    })}
    {householdLatest && <p>総務省・CTIミクロ（e-Stat）：原指数 {indexNumber.format(householdLatest.value)}（<time dateTime={householdLatest.observed_at}>{monthLabel(householdLatest.observed_at)}</time>）、比較範囲の最新観測の保存受領 <time dateTime={householdLatest.received_at}>{formatJstDateTime(householdLatest.received_at)}</time></p>}
    {housingReceipt && <p>国交省・住宅着工統計（e-Stat）：表示期間中の最終保存受領 <time dateTime={housingReceipt}>{formatJstDateTime(housingReceipt)}</time></p>}
    {existingVolume && <p>国交省・既存住宅販売量指数：公表 <time dateTime={existingVolume.published_on}>{existingVolume.published_on}</time>、保存受領 <time dateTime={existingVolume.received_at}>{formatJstDateTime(existingVolume.received_at)}</time>。</p>}
    {renovationReceipt && <p>国交省・建築物リフォーム・リニューアル調査：表示期間中の最終保存受領 <time dateTime={renovationReceipt}>{formatJstDateTime(renovationReceipt)}</time></p>}
    {property && <p>BIS・住宅価格指数：最新観測の保存受領 <time dateTime={property.latest.received_at}>{formatJstDateTime(property.latest.received_at)}</time></p>}
    {loans && <p>日銀・新規長期貸出約定平均金利：最新観測の保存受領 <time dateTime={loans.latest.received_at}>{formatJstDateTime(loans.latest.received_at)}</time></p>}
    {hasCredit && jpCredit && <CreditSourceReceipts rows={jpCredit} />}
    {orders && <CapitalOrdersEvidence row={orders} />}
    {credit?.common_loan_rates && <p>同月比較の保存受領：新規長期 <time>{formatJstDateTime(credit.common_loan_rates.new_long_term.received_at)}</time>、残高長期 <time>{formatJstDateTime(credit.common_loan_rates.stock_long_term.received_at)}</time>{credit.common_loan_rates.stock_short_term && <>、残高短期 <time>{formatJstDateTime(credit.common_loan_rates.stock_short_term.received_at)}</time></>}。</p>}
    <p>保存受領は初回公表時刻ではなく、公表後の改定を含む場合があります。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-4 divide-y">
      {consumption.points.length > 0 && <div><p className="type-meta text-muted-foreground">企業で確認：数量・単価・解約率、任意消費と必需需要</p><Consumption activity={consumption} comparison={householdComparison} /></div>}
      {(confidence.points.length > 0 || wages.points.length > 0 || unemployment.points.length > 0) && <div className="grid min-w-0 gap-3 pb-3">
        <div><h3 className="type-heading">消費の先行材料・雇用</h3></div>
        <Value label="消費者態度指数（pt）" series={confidence} />
        <LineChart series={[confidence]} name="国内消費者態度指数の観測推移" unit="pt" />
        {wage ? <>
          <WagePurchasingPower observation={wage} /><Value label="失業率" series={unemployment} rate />
        </> : <div className="grid grid-cols-2 gap-3"><Value label="実質賃金指数" series={wages} /><Value label="失業率" series={unemployment} rate /></div>}
      </div>}
      {(housing || existingVolumeVisible || property || renovation) && <div className="grid min-w-0 gap-3 pb-3"><p className="type-meta text-muted-foreground">企業で確認：開発・仲介と補修・維持の売上構成、受注・回収・在庫</p><Housing observation={housing} />{existingVolume && <ExistingHousingVolume observation={existingVolume} />}{property && <ResidentialPrice observation={property} />}{renovation && <RenovationOrders observation={renovation} />}</div>}
      {orders && <CapitalOrders row={orders} />}
      {(hasRates || loans || hasCredit) && <div className="grid min-w-0 gap-2">
        <div><h3 className="type-heading">金利</h3><p className="type-meta text-muted-foreground">企業で確認：変動借入、固定満期・借換時期、利息と必要投資後の現金</p></div>
        {hasRates && <>
          <div className="grid grid-cols-2 gap-3"><Value label="無担保コールO/N" series={call} rate daily color="bg-chart-1" /><Value label="10年国債利回り" series={jgb} rate daily color="bg-chart-3" /></div>
          <LineChart series={[call, jgb]} name="短期実効金利と10年国債利回りの観測推移" unit="percent" />
        </>}
        {loans && <NewLoanRate observation={loans} />}
        {hasCredit && credit && <JapanCredit observation={credit} />}
      </div>}
    </div>
  </SectionCard>
}

type RealPersonalAmount = NonNullable<MarketObservation['us_real_consumption'] | MarketObservation['us_real_disposable_income']>

function PersonalAmount({ label, observation }: { label: string, observation: RealPersonalAmount }) {
  return <div className="grid min-w-0 gap-0.5">
    <dt className="type-meta text-muted-foreground">{label}</dt>
    <dd className="type-heading"><NumericText text={observation.year_on_year_pct === null ? indexNumber.format(observation.latest.value) : formatSignedChange(observation.year_on_year_pct)} /></dd>
    <dd className="type-meta text-muted-foreground"><time dateTime={observation.latest.observed_at}>{monthLabel(observation.latest.observed_at)}</time> · {observation.year_on_year_pct === null ? '十億ドル・年率' : '前年同月比'}</dd>
  </div>
}

export function UsFundingObservationCard({ observation }: { observation: MarketObservation }) {
  const lower = seriesFor(observation, 'us.fed_funds.lower')
  const upper = seriesFor(observation, 'us.fed_funds.upper')
  const treasury = seriesFor(observation, 'us.10y')
  const hy = seriesFor(observation, 'credit.us_hy_oas')
  const ccc = seriesFor(observation, 'credit.us_ccc_oas')
  const fx = seriesFor(observation, 'usd_jpy')
  const series = [lower, upper, treasury, hy, ccc, fx]
  const consumption = observation.us_real_consumption
  const income = observation.us_real_disposable_income
  const orders = observation.capital_goods_orders?.find(row => row.series_id === 'us.core_capex_orders')
  const sloos = observation.credit_conditions?.series.find(row => row.series_id === 'fred-drtscilm')
  const hasSloos = sloos?.latest != null
  const hasCreditSpreads = [hy, ccc].some(item => item.points.length > 0)
  if (!consumption && !income && !hasSloos && !orders && series.every(item => item.points.length === 0)) return null
  return <SectionCard title="米国景気・資金調達の観測" description={<span className="type-meta">観測基準日 <time dateTime={observation.as_of}>{observation.as_of}</time> · 実際の観測日は各値に表示</span>} padded hint={<div className="grid gap-2">
    <p>FFは政策目標レンジ、国債は市場利回り。債券OASは国債に対するオプション調整後スプレッドで、CCC以下とHY全体では構成が異なります。個社借入金利・民間融資の損失を示すものではありません。</p>
    <p>為替はECB同一日の参考レートから得た円/ドル。実際の約定・将来予測ではありません。いずれも月内の最終観測値で、観測日が異なる場合は同時点の比較ではありません。</p>
    {hasSloos && sloos && <>
      <p>FRBの融資担当者調査（<a className="underline" href="https://fred.stlouisfed.org/series/DRTSCILM" target="_blank" rel="noreferrer">SLOOS</a>）は大企業・中堅企業向け商工業融資の基準を厳格化した国内銀行の純割合（厳格化−緩和）です。正の値は厳格化、日銀短観の正の貸出態度DIとは方向が逆です。表示月は原表四半期座標で、貸出実績や企業の借入金利ではありません。</p>
      <CreditSourceReceipts rows={[sloos]} />
    </>}
    {orders && <CapitalOrdersEvidence row={orders} />}
    {series.map(sourceReceipt)}
    {consumption && <p>BEA・<a className="underline" href="https://fred.stlouisfed.org/series/PCEC96" target="_blank" rel="noreferrer">実質個人消費（FRED）</a>：季調済み年率・2017年連鎖価格（十億ドル）。同じ完全取得確認の採用原値、同じ月の前年値だけを比較します。完全確認 <time dateTime={consumption.collection_checked_at}>{formatJstDateTime(consumption.collection_checked_at)}</time>。最新値の実保存受領 <time dateTime={consumption.latest.received_at}>{formatJstDateTime(consumption.latest.received_at)}</time>。</p>}
    {income && <p>BEA・<a className="underline" href="https://fred.stlouisfed.org/series/DSPIC96" target="_blank" rel="noreferrer">実質可処分個人所得（FRED）</a>：個人経常税控除後の実質所得総額、季調済み年率・2017年連鎖価格（十億ドル）。世帯中央値・賃金や個人の貯蓄率ではありません。各系列の完全取得確認と同じ観測月の前年値だけを使います。完全確認 <time dateTime={income.collection_checked_at}>{formatJstDateTime(income.collection_checked_at)}</time>。最新値の実保存受領 <time dateTime={income.latest.received_at}>{formatJstDateTime(income.latest.received_at)}</time>。所得と消費の伸びの差から借入や貯蓄を推定しません。</p>}
  </div>}>
    <div className="grid min-w-0 gap-4 divide-y">
      {consumption && !income && <div className="grid gap-1 pb-3">
        <h3 className="type-heading">実質個人消費</h3>
        <div className="flex items-baseline justify-between"><time className="type-meta text-muted-foreground" dateTime={consumption.latest.observed_at}>{monthLabel(consumption.latest.observed_at)}</time>
          <div className="text-right type-meta text-muted-foreground">{consumption.year_on_year_pct === null ? '十億ドル・年率 ' : '前年同月比 '}<NumericText className="type-heading text-foreground" text={consumption.year_on_year_pct === null ? indexNumber.format(consumption.latest.value) : formatPct(consumption.year_on_year_pct, { sign: true })} /></div>
        </div>
        <p className="type-meta text-muted-foreground">企業で確認：現地の需要、価格と数量。日本の消費変化をそのまま当てはめない</p>
      </div>}
      {income && <div className="grid gap-2 pb-3">
        <div className="flex flex-wrap items-baseline justify-between gap-x-2">
          <h3 className="type-heading">実質消費・所得</h3>
          {consumption && <span className="type-meta text-muted-foreground">{consumption.latest.observed_at === income.latest.observed_at ? '同じ観測月' : '観測月が異なる'}</span>}
        </div>
        <dl className={consumption ? 'grid grid-cols-2 gap-3' : 'grid gap-2'}>
          {consumption && <PersonalAmount label="実質個人消費" observation={consumption} />}
          <PersonalAmount label="実質可処分個人所得" observation={income} />
        </dl>
        <p className="type-meta text-muted-foreground">企業で確認：現地の需要、価格と数量。日本の消費変化をそのまま当てはめない</p>
      </div>}
      {orders && <CapitalOrders row={orders} />}
      {[lower, upper, treasury].some(item => item.points.length > 0) && <div className="grid gap-2 pb-3">
        <h3 className="type-heading">米国金利</h3>
        <div className="grid grid-cols-2 gap-3"><Value label="FF目標下限" series={lower} rate daily /><Value label="FF目標上限" series={upper} rate daily color="bg-chart-1" /></div>
        <Value label="10年国債利回り" series={treasury} rate daily color="bg-chart-3" />
        <LineChart series={[upper, treasury]} name="米FF目標上限と10年国債利回りの観測推移" unit="percent" />
      </div>}
      {(hasCreditSpreads || hasSloos) && <div className="grid gap-2 pb-3">
        <div><h3 className="type-heading">企業信用</h3><p className="type-meta text-muted-foreground">企業で確認：借換必要額、固定・変動金利、利払・税・投資・元本後の普通株主現金</p></div>
        {hasCreditSpreads && <>
          <div className="grid grid-cols-2 gap-3"><Value label="HY全体 OAS" series={hy} rate daily color="bg-chart-1" /><Value label="CCC以下 OAS" series={ccc} rate daily color="bg-chart-3" /></div>
          <LineChart series={[hy, ccc]} name="米国HY全体とCCC以下の信用スプレッド観測推移" unit="percent" />
        </>}
        {hasSloos && sloos && <dl className="border-t pt-2"><CreditValue row={sloos} /></dl>}
      </div>}
      {fx.points.length > 0 && <div className="grid gap-2">
        <div><h3 className="type-heading">USD/JPY</h3><p className="type-meta text-muted-foreground">企業で確認：受取・支払通貨、価格転嫁・ヘッジ。円換算の見返りは別に比べる</p></div>
        <Value label="円/ドル" series={fx} daily />
        <LineChart series={[fx]} name="USD/JPYの参考為替レート観測推移" unit="jpy-per-usd" />
      </div>}
    </div>
  </SectionCard>
}
