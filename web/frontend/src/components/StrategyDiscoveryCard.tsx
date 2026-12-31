import { ArrowRight, ExternalLink } from 'lucide-react'

import { publicOpportunityEvidence } from '../api/opportunities'
import type { DiscoveryMethodCaseResult, DiscoveryMethodComparison, TrialReview } from '../api/types'
import { formatComparisonFraction, formatGroupedDecimal, formatJstDateTime, formatYen } from '../lib/format'
import { RESEARCH_LANE_LABELS } from '../lib/strategy-presentation'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { TrialReviewSummary } from './StrategyTrialReview'
import { CardDisclosureSummary } from './ui/card'

const hundredMillions = new Intl.NumberFormat('ja-JP', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

function cashAmount(yen: number) {
  return yen !== 0 && Math.abs(yen) < 1_000_000 ? formatYen(yen) : `${hundredMillions.format(yen / 100_000_000)}億円`
}

function Count({ label, count, detail }: { label: string; count: number; detail?: string }) {
  return <div className="grid min-w-0 gap-1">
    <dt className="type-meta text-muted-foreground">{label}</dt>
    <dd className="type-heading text-lg">
      <NumericText text={formatGroupedDecimal(String(count))} /><span className="ml-1 type-meta font-normal">件</span>
      {detail && <span className="block type-meta font-normal text-muted-foreground">{detail}</span>}
    </dd>
  </div>
}

function CashComparison({ item }: { item: DiscoveryMethodCaseResult }) {
  const raw = item.reported.cash_after_capex_yen
  const sensitivity = item.interpretation.cash_after_adjustments_yen
  const prior = item.interpretation.prior_year_cash_after_adjustments_yen
  const hasPrior = prior != null
  const rows = [
    { label: '報告年次CF（設備取得後）', amount: raw, color: 'bg-muted-foreground' },
    ...(hasPrior ? [{ label: '調整後の参考額（前年度）', amount: prior, color: 'bg-primary-ink' }] : []),
    { label: hasPrior ? '調整後の参考額（当年度）' : '調整後の参考額', amount: sensitivity, color: 'bg-primary-ink' },
  ]
  const min = Math.min(0, ...rows.map(row => row.amount))
  const max = Math.max(0, ...rows.map(row => row.amount))
  const span = max - min || 1
  const position = (amount: number) => 100 * (amount - min) / span
  return <figure className="grid min-w-0 gap-3">
    <figcaption className="type-meta text-muted-foreground">{hasPrior ? '当年度の報告額と分析上の調整感応' : '同じ年度の報告額と分析上の調整感応'}</figcaption>
    {rows.map(({ label, amount, color }) => <div className="grid gap-1" key={label}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 type-body">
        <span>{label}</span><NumericText className="font-semibold" text={cashAmount(amount)} />
      </div>
      <div aria-hidden="true" className="relative h-2 rounded-full bg-surface-subtle">
        <div className={`absolute h-2 rounded-full ${color}`} style={{ left: `${Math.min(position(0), position(amount))}%`, width: `${100 * Math.abs(amount) / span}%` }} />
        {min < 0 && <div className="absolute inset-y-0 w-px bg-foreground" style={{ left: `${position(0)}%` }} />}
      </div>
    </div>)}
  </figure>
}

function MethodCase({ item }: { item: DiscoveryMethodCaseResult }) {
  const { reported, interpretation } = item
  const source = /^S[0-9A-Z]{7}$/.test(reported.source_doc_id)
    ? publicOpportunityEvidence(`https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/${reported.source_doc_id}.pdf`) : undefined
  const fiscalPeriod = `${reported.period_end.slice(0, 4)}年${Number(reported.period_end.slice(5, 7))}月期`
  const basis = reported.consolidation_basis === 'consolidated' ? '連結' : '単体'
  return <section className="grid min-w-0 gap-3 border-t pt-3">
    <div className="flex flex-wrap items-center justify-between gap-x-3">
      <div className="min-w-0">
        <p className="type-meta text-muted-foreground">個社の研究例（正式評価ではない）</p>
        <h3 className="type-heading wrap-anywhere">{item.company_name} · {item.ticker}</h3>
      </div>
      {source && <a href={source} target="_blank" rel="noreferrer noopener" className="inline-flex min-h-11 items-center gap-1 type-meta text-muted-foreground underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
        有価証券報告書<ExternalLink aria-hidden="true" className="size-4 shrink-0" />
      </a>}
    </div>
    <div className="flex flex-wrap items-center gap-2 type-body">
      <span className="text-muted-foreground">従来：{RESEARCH_LANE_LABELS[item.prior_lane]}</span>
      <ArrowRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
      <span className="font-medium text-primary-ink">変更後：{RESEARCH_LANE_LABELS[item.new_lane]}</span>
    </div>
    <p className="type-meta text-muted-foreground"><time dateTime={reported.period_end}>{fiscalPeriod}</time> · {basis}</p>
    <CashComparison item={item} />
    <p className="border-l-2 border-primary-action pl-3 type-body report-prose">{interpretation.research_conclusion}</p>
    <div className="grid gap-1">
      <p className="type-meta text-muted-foreground">この企業で確かめること</p>
      <p className="type-body report-prose">{interpretation.decision_question}</p>
    </div>
    <details className="type-body">
      <CardDisclosureSummary>調整の根拠</CardDisclosureSummary>
      <div className="grid gap-2 type-body">
        <p className="type-meta text-muted-foreground"><time dateTime={reported.period_start}>{reported.period_start}</time>〜<time dateTime={reported.period_end}>{reported.period_end}</time> · {basis}</p>
        <p>営業CF <NumericText text={cashAmount(reported.operating_cash_yen)} /> − 設備取得 <NumericText text={cashAmount(reported.capex_yen)} /> · 時価総額に対する年次CF <NumericText text={formatComparisonFraction(reported.reported_cash_yield)} /></p>
        <p className="report-prose">{interpretation.adjustment_basis}</p>
      </div>
    </details>
  </section>
}

export function StrategyDiscoveryCard({ comparison, review }: { comparison: DiscoveryMethodComparison; review: TrialReview }) {
  const { source, counts, research_case: researchCase } = comparison
  return <SectionCard title="発掘方法の比較" description="年次の営業CFから設備取得を引いた額も探索に使う" hint={<div className="grid gap-2">
    <p>同じ銘柄群で、株価などの共通条件が一致する旧版と新版を比較。追加した銘柄のうち従来の財務経路がなかったもの、その中で主な調査経路が変わったものを数えます。買付件数や投資成績ではありません。</p>
    <p>追加の年次CF比較：通常の探索 {counts.ordinary_added}件、非公開化関連の別枠との重複 {counts.nonpublic_event_overlap}件。</p>
    <p>固定時の公開時刻：従来 <time dateTime={source.before_published_at}>{formatJstDateTime(source.before_published_at)}</time>、変更後 <time dateTime={source.after_published_at}>{formatJstDateTime(source.after_published_at)}</time>。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-3">
      <p className="type-meta text-muted-foreground">同じ日本株 <NumericText text={formatGroupedDecimal(String(source.population_count))} />銘柄 · <time dateTime={source.as_of}>{source.as_of}</time> · 調査の比較</p>
      <TrialReviewSummary review={review} />
      <dl className="grid grid-cols-3 gap-2 rounded-lg bg-surface-subtle p-3 sm:gap-4 sm:p-4">
        <Count label="年次CF比較を追加" count={counts.reported_cash_added} />
        <Count label="うち従来の財務経路なし" count={counts.prior_finance_paths_absent} />
        <Count label="そのうち主な調査経路変更" count={counts.lane_changed}
          detail={`別の財務調査 ${formatGroupedDecimal(String(counts.changed_to_research))}件・資料確認 ${formatGroupedDecimal(String(counts.changed_to_input_review))}件`} />
      </dl>
      {researchCase && <MethodCase item={researchCase} />}
    </div>
  </SectionCard>
}
