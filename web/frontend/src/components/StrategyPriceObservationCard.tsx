import type { HistoricalPriceObservation, TrialReview } from '../api/types'
import { formatComparisonFraction, formatGroupedDecimal, formatJstDateTime, formatPct } from '../lib/format'
import { RESEARCH_LANE_LABELS } from '../lib/strategy-presentation'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { TrialDecision, TrialNextAction } from './StrategyTrialReview'

const count = (value: number) => formatGroupedDecimal(String(value))

function DistributionChart({ groups }: { groups: HistoricalPriceObservation['groups'] }) {
  // Keep one symmetric percentage scale for every group. The intervals and
  // medians are computed from the fixed observations by the engine.
  const magnitude = Math.max(0, ...groups.flatMap(group =>
    group.p25 === null || group.p75 === null ? [] : [Math.abs(Number(group.p25)), Math.abs(Number(group.p75))]))
  const limit = Math.max(0.05, Math.ceil(magnitude * 1.08 * 20) / 20)
  const position = (fraction: number) => 100 * (fraction + limit) / (2 * limit)
  return <figure className="grid min-w-0 gap-3">
    <figcaption className="flex flex-wrap items-center gap-x-4 gap-y-1 type-meta text-muted-foreground">
      <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="h-1 w-5 rounded-full bg-muted-foreground" />中央50%の範囲</span>
      <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-2.5 rounded-full bg-primary-ink" />中央値</span>
    </figcaption>
    {groups.map(group => <div key={group.lane} className="grid min-w-0 gap-1.5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 type-body">
        <span className="font-medium">{RESEARCH_LANE_LABELS[group.lane]}</span>
        {group.median !== null && <NumericText className="font-semibold" text={formatComparisonFraction(group.median)} />}
      </div>
      {group.p25 !== null && group.median !== null && group.p75 !== null ? <>
        <div aria-hidden="true" className="relative h-4" data-price-observation-range={group.lane}>
          <div className="absolute inset-x-0 top-1/2 h-px bg-border" />
          <div className="absolute inset-y-0 left-1/2 w-px bg-border-strong" />
          <div className="absolute top-1/2 h-1 -translate-y-1/2 rounded-full bg-muted-foreground" style={{
            left: position(Number(group.p25)) + '%', width: (position(Number(group.p75)) - position(Number(group.p25))) + '%',
          }} />
          <div className="absolute top-1/2 size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border border-surface bg-primary-ink" style={{ left: position(Number(group.median)) + '%' }} />
        </div>
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 type-meta text-muted-foreground">
          <span>観測 {count(group.observed)}/{count(group.population)}件</span>
          <span>中央50% <NumericText text={formatComparisonFraction(group.p25)} />〜<NumericText text={formatComparisonFraction(group.p75)} /></span>
        </div>
      </> : <p className="type-meta text-muted-foreground">観測 {count(group.observed)}/{count(group.population)}件（分布未観測）</p>}
    </div>)}
    {groups.some(group => group.median !== null) && <div className="flex justify-between border-t pt-1 type-meta text-muted-foreground" aria-hidden="true">
      {[-limit, -limit / 2, 0, limit / 2, limit].map(tick =>
        <NumericText key={tick} text={formatPct(tick * 100)} />)}
    </div>}
  </figure>
}

export function StrategyPriceObservationCard({ observation, review }: { observation: HistoricalPriceObservation; review: TrialReview }) {
  const { source, coverage, groups } = observation
  const unresolvedReasons = [
    ['reported_no_trade', '期間中に取引なしの日あり'],
    ['missing_primary_row', '原表で行を確認できない日あり'],
    ['invalid_or_nontraded_ohlcv', '利用可能な価格がない'],
    ['action_or_unproved_share_unit', '株式単位・権利の変化または未確認'],
    ['conflicting_or_invalid_primary_identity', '銘柄の同一性未確認'],
  ] as const
  return <SectionCard title="発掘経路のその後の値動き" description="当時の調査分類と、その後に観測できた株価を比較" hint={<div className="grid gap-2">
    <p>当時公開された分類を固定し、対象期間の初日の寄値から最終日の終値までを、期間終了後に比較しました。原表に株式単位・権利の変化が記録された銘柄や、同じ単位を確認できない銘柄は分布に含めません。</p>
    <p>配当・売買費用を含まない値動きであり、約定・運用損益・長期の投資成績・分類の因果効果ではありません。観測の有無は流動性など、各群の値動きは業種・企業規模などにも左右されます。</p>
    <p>分類時点（旧v3） <time dateTime={source.as_of}>{source.as_of}</time>。公開 <time dateTime={source.selection_published_at}>{formatJstDateTime(source.selection_published_at)}</time>、公開確認 <time dateTime={source.first_verified_readback_at}>{formatJstDateTime(source.first_verified_readback_at)}</time>。</p>
    {coverage.unresolved > 0 && <p>価格未観測の理由（重複あり）：{unresolvedReasons.filter(([key]) => coverage.unresolved_reasons[key] > 0).map(([key, label]) => label + ' ' + count(coverage.unresolved_reasons[key]) + '件').join('、')}。</p>}
    {(coverage.old_only_current > 0 || coverage.current_only_excluded > 0) && <p>検証に使った比較時点の銘柄群にない当時の {count(coverage.old_only_current)}件も母集団に残し、比較時点だけの {count(coverage.current_only_excluded)}件は加えていません。</p>}
  </div>} padded>
    <div className="grid min-w-0 gap-4">
      <TrialDecision review={review} />
      <div className="grid gap-1 rounded-lg bg-surface-subtle p-3 sm:p-4">
        <p className="type-meta text-muted-foreground">日本株 · <time dateTime={source.first_session}>{source.first_session} 寄</time>〜<time dateTime={source.last_session}>{source.last_session} 終値</time> · {source.session_count}取引日</p>
        <p className="type-body">価格を観測 <NumericText className="font-semibold type-numeric" text={count(coverage.observed)} />/{count(coverage.population)}件{coverage.population > 0 && <span className="type-meta text-muted-foreground">（<NumericText text={formatPct(100 * coverage.observed / coverage.population)} />）</span>}{coverage.unresolved > 0 && <span className="block type-meta text-muted-foreground">価格未観測 {count(coverage.unresolved)}件</span>}</p>
      </div>
      <DistributionChart groups={groups} />
      <p className="type-meta text-muted-foreground">株価の変化率（配当・売買費用を含まない）。価格未観測の銘柄は0%として扱いません。</p>
      <TrialNextAction review={review} />
    </div>
  </SectionCard>
}
