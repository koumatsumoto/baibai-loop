import type { FundItem } from '../api/types'
import { FUND_BROKER, FUND_CONCLUSIONS } from '../api/funds'
import { publicOpportunityEvidence } from '../api/opportunities'
import { formatComparisonFraction, formatEstimatedAmount, formatGroupedDecimal, formatJstDateTime, formatLocalAmount } from '../lib/format'
import { ETF_COUNTRIES } from '../lib/nav'
import { NumericText } from './NumericText'
import { OpportunityBar } from './OpportunityBar'
import { SectionCard } from './SectionCard'
import { CardDisclosureSummary } from './ui/card'

const STRUCTURES = { physical: '現物', futures: '先物', synthetic: '合成', mixed: '混合', unknown: '未確認' } as const
const HEDGES = { hedged_to_jpy: '円ヘッジあり', hedged_other: '他通貨ヘッジ', unhedged: 'ヘッジなし', unknown: '未確認' } as const
const RETURNS = { price: '価格指数', net_total_return: '税引後配当込み', gross_total_return: '税引前配当込み', total_return_unspecified: '配当込み（税区分未確認）', unknown: '未確認' } as const
const MARKETS = { JP: '日本上場', US: '米国上場' } as const

function Rate({ value, sign = true }: { value: string, sign?: boolean }) {
  const text = formatComparisonFraction(value)
  const positive = sign && !value.startsWith('-') && /[1-9]/.test(value) && !text.endsWith('超')
  return <NumericText text={positive ? '+' + text : text} />
}

function SourceNumbers({ item, ids }: { item: FundItem, ids: readonly string[] }) {
  const numbers = item.sources.flatMap((source, index) => ids.includes(source.id) ? [index + 1] : [])
  return numbers.length > 0 && <span className="type-meta text-muted-foreground">（出典 {numbers.join('、')}）</span>
}

export function FundFee({ item }: { item: FundItem }) {
  return item.fee ? <Rate value={item.fee.annual_fraction} sign={false} /> : <span className="type-meta text-muted-foreground">未確認</span>
}

function FundComparison({ item }: { item: FundItem }) {
  const comparison = item.comparison
  if (!comparison) return <p className="type-meta text-muted-foreground">円現金との同条件比較は未評価です。</p>
  const scale = Math.max(1e-12, ...comparison.scenarios.map(row => Math.abs(Number(row.return_jpy_fraction))))
  return <section className="grid min-w-0 gap-3 border-t pt-3">
    <div><h3 className="type-heading">条件別の円建て損益</h3><p className="type-meta text-muted-foreground">期間末 {item.horizon_end} · 税引前・想定売買費用込み（確率未設定）</p></div>
    <p className="type-body">円現金 年率 <Rate value={comparison.cash_annual_fraction} sign={false} /> · 同期間 <Rate value={comparison.cash_period_return_fraction} /></p>
    <p className="type-meta text-muted-foreground">比較口数 <NumericText text={formatGroupedDecimal(String(comparison.units))} /> · 買付時想定費用 <NumericText text={formatLocalAmount(comparison.buy_fee, item.listing_currency)} />
      {item.listing_currency === 'USD' && <> · 取得時実効換算 <NumericText text={formatGroupedDecimal(comparison.entry_fx_jpy_per_currency)} /> 円/USD</>}</p>
    <ul className="grid gap-3">{comparison.scenarios.map((row, index) => <li key={index} className="grid min-w-0 gap-1">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <span className="type-body font-medium">{row.label}</span>
        <span className="type-heading"><Rate value={row.return_jpy_fraction} /> · <NumericText text={formatEstimatedAmount(row.profit_jpy, 'JPY')} /></span>
      </div>
      <OpportunityBar fraction={Number(row.return_jpy_fraction) / scale} kind="return" />
      <span className="type-meta text-muted-foreground">{row.cash_meets ? '円現金以上' : '円現金未満'}</span>
      <p className="type-body report-prose">{row.basis}</p>
      <p className="type-meta text-muted-foreground">期末想定換算額/口 <NumericText text={formatLocalAmount(row.terminal_price, item.listing_currency)} />
        {' · '}分配/口 <NumericText text={formatLocalAmount(row.distributions_per_unit, item.listing_currency)} />
        {' · '}売却時想定費用 <NumericText text={formatLocalAmount(row.sell_fee, item.listing_currency)} />
        {item.listing_currency === 'USD' && <> · 売却時実効換算 <NumericText text={formatGroupedDecimal(row.exit_fx_jpy_per_currency)} /> 円/USD</>}
      </p>
    </li>)}</ul>
  </section>
}

export function FundDetail({ item }: { item: FundItem }) {
  return <SectionCard title={item.name + ' · ' + item.ticker}
    description={<span className="type-meta">{ETF_COUNTRIES[item.exposure_country]} · 評価日 <time dateTime={item.as_of}>{item.as_of}</time></span>}
    hint={<div className="grid gap-2">
      <p>連動指数、売買通貨と為替ヘッジ、運用方式、費用、取扱確認を分けて比べます。円で売買できても円ヘッジとは限りません。原資産参照通貨は残存為替リスクの全体ではありません。</p>
      <p>取引価格と基準価額は日付・通貨・単位が異なることがあり、差は企業の割安度ではありません。試算は条件別で、発注価格や約定、利益を保証しません。</p>
    </div>} padded>
    <div className="grid min-w-0 gap-4 type-body">
      <div><p className="type-heading border-l-2 border-primary-action pl-3">{FUND_CONCLUSIONS[item.conclusion]}</p>
        <p className="mt-2 report-prose">{item.rationale}</p></div>
      <dl className="grid grid-cols-2 gap-3 rounded-lg bg-surface-subtle p-3 [&_dt]:type-meta [&_dt]:text-muted-foreground [&_dd]:font-medium">
        <div className="col-span-2"><dt>連動指数</dt><dd className="wrap-anywhere">{item.benchmark.name}</dd>
          <dd className="type-meta font-normal">{RETURNS[item.benchmark.return_basis]} · 指数通貨 {item.benchmark.currency ?? '未確認'} <SourceNumbers item={item} ids={item.benchmark.source_ids} /></dd></div>
        <div><dt>上場・売買通貨</dt><dd>{MARKETS[item.market]} · {item.listing_currency}</dd><dd className="type-meta font-normal">{item.mic}</dd></div>
        <div><dt>原資産参照通貨</dt><dd>{item.underlying_currency ?? '未確認'}</dd></div>
        <div><dt>ファンド通貨・ヘッジ</dt><dd>{item.fund_currency ?? '未確認'} · {HEDGES[item.hedge]}</dd></div>
        <div><dt>運用方式</dt><dd>{STRUCTURES[item.structure]} <SourceNumbers item={item} ids={item.product_source_ids} /></dd></div>
        <div className="col-span-2"><dt>年率費用</dt><dd><FundFee item={item} /></dd>{item.fee && <dd className="type-meta font-normal">{item.fee.basis}{item.fee.as_of && ' · 資料日 ' + item.fee.as_of} <SourceNumbers item={item} ids={item.fee.source_ids} /></dd>}</div>
      </dl>
      <div className="grid gap-1">
        <p className="type-heading">{FUND_BROKER[item.broker.status]} <span className="type-meta text-muted-foreground font-normal">確認日 {item.broker.checked_on}</span></p>
        <p className="report-prose">{item.broker.detail} <SourceNumbers item={item} ids={item.broker.source_ids} /></p>
        <p className="type-meta text-muted-foreground">売買単位 {item.lot_size === null ? '未確認' : <><NumericText text={formatGroupedDecimal(String(item.lot_size))} /> 口</>}</p>
      </div>
      <section className="grid gap-2 border-t pt-3">
        <h3 className="type-heading">取引価格と基準価額</h3>
        <dl className="grid grid-cols-2 gap-3">
          <div className="grid gap-1 min-w-0">
            <dt className="type-meta text-muted-foreground">{item.quote?.basis === 'split_adjusted_close' ? '分割調整済参考価格（発注価格ではない）' : '原値終値（参考・1口）'}</dt>
            <dd className="type-heading wrap-anywhere">{item.quote ? <NumericText text={formatLocalAmount(item.quote.price, item.quote.currency)} /> : '未確認'}</dd>
            {item.quote && <dd className="type-meta text-muted-foreground">{item.quote.date} <SourceNumbers item={item} ids={item.quote.source_ids} /></dd>}
            {item.quote?.daily_volume_units != null && <dd className="type-meta text-muted-foreground">当日出来高 <NumericText text={formatGroupedDecimal(String(item.quote.daily_volume_units))} /> 口</dd>}
          </div>
          <div className="grid gap-1 min-w-0">
            <dt className="type-meta text-muted-foreground">基準価額</dt>
            <dd className="type-heading wrap-anywhere">{item.nav ? <NumericText text={formatLocalAmount(item.nav.price, item.nav.currency)} /> : '未確認'}</dd>
            {item.nav && <dd className="type-meta text-muted-foreground">{formatGroupedDecimal(String(item.nav.units))} 口当たり · {item.nav.date} · {item.nav.basis} <SourceNumbers item={item} ids={item.nav.source_ids} /></dd>}
          </div>
        </dl>
        {item.index_valuation && <div className="grid gap-1 border-t pt-2">
          <p className="type-heading">連動指数の参考評価</p><p className="type-meta text-muted-foreground">{item.index_valuation.as_of} · {item.index_valuation.basis} <SourceNumbers item={item} ids={item.index_valuation.source_ids} /></p>
          <dl className="grid grid-cols-2 gap-2">
            <div><dt className="type-meta text-muted-foreground">PER</dt><dd>{item.index_valuation.pe === null ? '未確認' : <><NumericText text={formatGroupedDecimal(item.index_valuation.pe)} /> 倍</>}</dd></div>
            <div><dt className="type-meta text-muted-foreground">PBR</dt><dd>{item.index_valuation.pb === null ? '未確認' : <><NumericText text={formatGroupedDecimal(item.index_valuation.pb)} /> 倍</>}</dd></div>
          </dl>
        </div>}
      </section>
      <FundComparison item={item} />
      <section className="grid gap-2 border-t pt-3">
        <h3 className="type-heading">反証と見直し条件</h3>
        <p className="report-prose">{item.countercase}</p>
        {item.risks.length > 0 && <ul className="grid list-disc gap-1 pl-4">{item.risks.map((risk, index) => <li className="report-prose" key={index}>{risk}</li>)}</ul>}
        <p className="font-medium report-prose">{item.revisit_when}</p>
      </section>
      {item.sources.length > 0 && <details className="border-t pt-2 type-body">
        <CardDisclosureSummary>出典・確認日</CardDisclosureSummary>
        <ol className="mt-2 grid list-decimal gap-2 pl-5">{item.sources.map(source => {
          const link = publicOpportunityEvidence(source.public_url)
          return <li className="type-meta wrap-anywhere" key={source.id}>
            {link ? <a className="text-foreground underline underline-offset-2" href={link} target="_blank" rel="noopener noreferrer">{source.label}</a> : source.label}
            <p className="text-muted-foreground">確認 {source.checked_on}{source.observed_on && ' · 観測 ' + source.observed_on}
              {source.received_at && <> · 受領 <time dateTime={source.received_at}>{formatJstDateTime(source.received_at)} JST</time></>}</p>
          </li>
        })}</ol>
      </details>}
    </div>
  </SectionCard>
}
