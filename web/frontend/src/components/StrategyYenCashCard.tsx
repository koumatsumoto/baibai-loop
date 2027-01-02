import { ArrowRight, ChevronRight } from 'lucide-react'
import { Link } from 'react-router'

import type { ProposalEntryBound, TrialReview, YenCashComparison } from '../api/types'
import { formatComparisonFraction, formatGroupedDecimal, formatLocalAmount } from '../lib/format'
import { strategyReportHref } from '../lib/strategy-presentation'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { TrialReviewSummary } from './StrategyTrialReview'

function Rate({ value }: { value: string | null }) {
  return value === null ? <span className="type-meta text-muted-foreground">未確認</span>
    : <NumericText text={formatComparisonFraction(value)} />
}

function CashMark({ meets }: { meets: boolean }) {
  return <span aria-hidden="true" className={`size-2 shrink-0${meets ? ' rounded-full bg-primary-ink' : ''}`} />
}

function CenterRate({ value, meets }: { value: string; meets: boolean }) {
  return <span className="inline-flex items-center gap-1 font-semibold">
    <CashMark meets={meets} /><Rate value={value} /><span className="sr-only">{meets ? '円現金以上' : '円現金未満'}</span>
  </span>
}

function Ceiling({ bound }: { bound: ProposalEntryBound }) {
  if (bound.status === 'bounded' && bound.maximum_price !== null) {
    return <NumericText text={formatLocalAmount(bound.maximum_price, 'USD')} />
  }
  return bound.status === 'below_display_unit' ? <NumericText text="0.01 USD未満" /> : '未確認'
}

export function StrategyYenCashCard({ comparison, review }: { comparison: YenCashComparison; review: TrialReview }) {
  const { source, receipt, assumptions } = comparison
  const shockLabel = <>円高 <NumericText text={formatComparisonFraction(assumptions.yen_strengthening_fraction).replace(/^\+/, '')} /></>
  const count = (value: number) => <><NumericText text={formatGroupedDecimal(String(value))} /><span className="ml-1 type-meta">件</span></>
  return <SectionCard title="米国株と円現金の比較" hint={<div className="grid gap-2">
    <p>同じ評価の1株価格・期末試算を使った配当抜き・税引前の比較です。評価日から期末までの <NumericText text={String(comparison.period_days)} /> 日で、円現金は年率 <Rate value={assumptions.cash_annual_return} />（単利の期間累計 <Rate value={comparison.cash_period_return} />）とします。基準価格の日付は <time dateTime={source.quote_date}>{source.quote_date}</time> です。</p>
    <p>株式費用：買付 <Rate value={assumptions.cost.buy_fraction} />、売却 <Rate value={assumptions.cost.sell_fraction} />（表示丸め）。為替の仮定は <NumericText text={formatGroupedDecimal(assumptions.reference_jpy_per_usd)} /> 円/ドル、換算費用は片側 <NumericText text={formatGroupedDecimal(assumptions.fx_cost_jpy_per_usd)} /> 円/ドル。円高時も企業価値は変えません。</p>
    <p>印は丸め前の中心想定と円現金の期間累計を比較した結果です。買値上限は同じ円現金に並ぶ参考価格のセント単位切捨てです。現時点の株価、注文の条件、採否や将来の運用成績ではありません。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-4">
      <p className="type-meta text-muted-foreground">米国株 {source.report_count}件（固定時の公開一覧{receipt.public_report_count}件中） · 評価日 <time dateTime={source.as_of}>{source.as_of}</time> · 期末 <time dateTime={source.horizon_end}>{source.horizon_end}</time></p>
      <div className="rounded-lg bg-surface-subtle p-3 sm:p-4">
        <p className="type-meta text-muted-foreground">円現金に並ぶか上回る中心想定</p>
        <div className="mt-2 flex items-center gap-3" aria-label={`円現金に並ぶか上回る中心想定：${comparison.neutral_cash_meets}件から${comparison.stressed_cash_meets}件`}>
          <div><p className="type-meta text-muted-foreground">円中立</p><span className="text-lg font-semibold type-numeric">{count(comparison.neutral_cash_meets)}</span></div>
          <ArrowRight aria-hidden="true" className="size-5 shrink-0 text-muted-foreground" />
          <div><p className="type-meta text-muted-foreground">{shockLabel}</p><span className="text-lg font-semibold text-primary-ink type-numeric">{count(comparison.stressed_cash_meets)}</span></div>
          <div aria-hidden="true" className="ml-auto min-w-0 flex-1 grid gap-2">
            <div className="h-2 rounded-full bg-surface"><div className="h-2 rounded-full bg-muted-foreground" style={{width: 100 * comparison.neutral_cash_meets / source.report_count + '%'}} /></div>
            <div className="h-2 rounded-full bg-surface"><div className="h-2 rounded-full bg-primary-ink" style={{width: 100 * comparison.stressed_cash_meets / source.report_count + '%'}} /></div>
          </div>
        </div>
      </div>
      <TrialReviewSummary review={review} />
      <div className="grid gap-2">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <h3 className="type-heading">銘柄別の円建て収益率</h3>
          <span className="inline-flex items-center gap-1.5 type-meta text-muted-foreground"><CashMark meets={true} />円現金以上（期間累計との比較）</span>
        </div>
        <ul className="divide-y border-y">
          {comparison.rows.map(item => <li key={item.assessment_id} className="grid min-w-0 gap-2 py-3">
            <Link to={strategyReportHref(item, 'US')} className="route-choice flex min-h-11 items-center justify-between gap-2 p-1.5 focus-visible:outline-2 focus-visible:outline-ring">
              <span className="min-w-0"><span className="block type-heading wrap-anywhere">{item.company_name ?? item.ticker}</span><span className="type-meta text-muted-foreground">{item.ticker}</span></span>
              <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
            </Link>
            <div className="grid grid-cols-[auto_minmax(0,1fr)_minmax(0,1fr)] gap-x-2 gap-y-1 px-1.5 type-body">
              <span /><span className="type-meta text-muted-foreground">円中立</span><span className="type-meta text-muted-foreground">{shockLabel}</span>
              <span>中心</span><CenterRate value={item.usual_neutral_yen_return} meets={item.neutral_cash_meets} /><CenterRate value={item.usual_stressed_yen_return} meets={item.stressed_cash_meets} />
              <span>景気悪化</span><span><Rate value={item.recession_neutral_yen_return} /></span><span><Rate value={item.recession_stressed_yen_return} /></span>
            </div>
            {item.recession_unavailable_reason !== null && <p className="px-1.5 type-meta text-muted-foreground">{item.recession_unavailable_reason}</p>}
            <div className="px-1.5 type-meta text-muted-foreground">基準価格 <NumericText text={formatLocalAmount(item.quote_price, 'USD')} /> · 中心の参考買値上限 <Ceiling bound={item.neutral_entry_bound} /> → <Ceiling bound={item.stressed_entry_bound} /></div>
          </li>)}
        </ul>
      </div>
    </div>
  </SectionCard>
}
