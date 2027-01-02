import type { HistoricalPriceCashComparison, HistoricalPriceObservation, TrialReview } from '../api/types'
import { formatComparisonFraction, formatGroupedDecimal, formatJstDateTime, formatPct, formatSignedChange } from '../lib/format'
import { RESEARCH_LANE_LABELS } from '../lib/strategy-presentation'
import { NumericText } from './NumericText'
import { SectionCard } from './SectionCard'
import { TrialReviewSummary } from './StrategyTrialReview'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from './ui/table'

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

function PriceCashBenchmark({ observation, comparison, review }: {
  observation: HistoricalPriceObservation
  comparison: HistoricalPriceCashComparison
  review: TrialReview
}) {
  const { assumptions } = comparison
  const countRate = (numerator: number, denominator: number) =>
    denominator > 0 ? formatPct(100 * numerator / denominator) : '未観測'
  return <div className="grid min-w-0 gap-3 border-t pt-4" data-historical-price-cash-benchmark>
    <h3 className="type-heading">費用・円現金との差（参考）</h3>
    <p className="type-meta text-muted-foreground">
      同じ固定価格を使用し、円現金は年率 <NumericText text={formatComparisonFraction(assumptions.cash_annual_return)} /> の単利、
      <NumericText text={String(comparison.period_days)} />暦日で <NumericText text={formatSignedChange(Number(comparison.cash_period_return) * 10000, 'bp')} />。
      費用は買付 <NumericText text={formatComparisonFraction(assumptions.cost.buy_fraction)} />、売却 <NumericText text={formatComparisonFraction(assumptions.cost.sell_fraction)} />。
      円現金に並ぶのに必要な株価上昇は <NumericText text={formatComparisonFraction(comparison.minimum_price_return)} />（表示丸め）。
      配当・税・実際の約定は含まず、因果効果や今後の勝率ではありません。
    </p>
    <TrialReviewSummary review={review} />
    <Table className="table-fixed type-body">
      <TableHeader>
        <TableRow>
          <TableHead>調査経路</TableHead>
          <TableHead className="text-right whitespace-normal">現金との差 中央値</TableHead>
          <TableHead className="text-right whitespace-normal">観測 現金以上</TableHead>
          <TableHead className="text-right whitespace-normal">全固定母集団の範囲</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {comparison.groups.map((group, index) => {
          const raw = observation.groups[index]
          const lower = group.cash_meets_observed, upper = group.possible_cash_meets_population_max
          return <TableRow key={group.lane}>
            <TableCell className="whitespace-normal">{RESEARCH_LANE_LABELS[group.lane]}</TableCell>
            <TableCell className="text-right whitespace-normal">{group.median_cash_excess === null ? '未観測'
              : <NumericText text={formatComparisonFraction(group.median_cash_excess).replace('%', ' pt')} />}</TableCell>
            <TableCell className="text-right whitespace-normal">{raw.observed === 0 ? '未観測' : <>
              <NumericText text={countRate(group.cash_meets_observed, raw.observed)} />
              <span className="block type-meta text-muted-foreground">{count(group.cash_meets_observed)}/{count(raw.observed)}件</span>
            </>}</TableCell>
            <TableCell className="text-right whitespace-normal">{raw.population === 0 ? '対象なし'
              : <><NumericText text={countRate(lower, raw.population)} />〜<NumericText text={countRate(upper, raw.population)} /></>}</TableCell>
          </TableRow>
        })}
      </TableBody>
    </Table>
    <p className="type-meta text-muted-foreground">全固定母集団の範囲は、価格未観測の銘柄が現金を上回らない場合から、すべて並ぶか上回る場合まで。未観測を横ばいとみなしません。</p>
  </div>
}

export function StrategyPriceObservationCard({ observation, review, cashComparison, cashReview }: {
  observation: HistoricalPriceObservation
  review: TrialReview
  cashComparison?: HistoricalPriceCashComparison | null
  cashReview?: TrialReview | null
}) {
  const { source, coverage, groups } = observation
  const unresolvedReasons = [
    ['reported_no_trade', '期間中に取引なしの日あり'],
    ['missing_primary_row', '原表で行を確認できない日あり'],
    ['invalid_or_nontraded_ohlcv', '利用可能な価格がない'],
    ['action_or_unproved_share_unit', '株式単位・権利の変化または未確認'],
    ['conflicting_or_invalid_primary_identity', '銘柄の同一性未確認'],
  ] as const
  return <SectionCard title="発掘経路のその後の値動き" description={<>年次CF追加前（<time dateTime={source.as_of}>{source.as_of}</time>）の調査分類と公開後の株価を比較</>} hint={<div className="grid gap-2">
    <p>当時公開された分類を固定し、対象期間の初日の寄値から最終日の終値までを、期間終了後に比較しました。途中に原表で取引なしと確認できた日があっても、この二つの価格と期間を通じた株式単位・権利の同一性が確認できれば含めます。原表の欠落や単位・権利の変化・未確認は分布に含めません。価格未観測の銘柄は横ばいとみなしません。</p>
    <p>配当・売買費用を含まない値動きであり、約定・運用損益・現行方式や長期の投資成績・分類の因果効果ではありません。観測の有無は流動性など、各群の値動きは業種・企業規模などにも左右されます。</p>
    <p>分類の公開 <time dateTime={source.selection_published_at}>{formatJstDateTime(source.selection_published_at)}</time>、公開確認 <time dateTime={source.first_verified_readback_at}>{formatJstDateTime(source.first_verified_readback_at)}</time>。</p>
    {coverage.unresolved > 0 && <p>価格未観測の理由（重複あり）：{unresolvedReasons.filter(([key]) => coverage.unresolved_reasons[key] > 0).map(([key, label]) => label + ' ' + count(coverage.unresolved_reasons[key]) + '件').join('、')}。</p>}
    {(coverage.old_only_current > 0 || coverage.current_only_excluded > 0) && <p>検証に使った比較時点の銘柄群にない当時の {count(coverage.old_only_current)}件も母集団に残し、比較時点だけの {count(coverage.current_only_excluded)}件は加えていません。</p>}
  </div>} padded>
    <div className="grid min-w-0 gap-4">
      <p className="type-meta text-muted-foreground">日本株 · <time dateTime={source.first_session}>{source.first_session} 寄</time>〜<time dateTime={source.last_session}>{source.last_session} 終値</time> · {source.session_count}取引日</p>
      <TrialReviewSummary review={review} />
      <div className="grid gap-1 rounded-lg bg-surface-subtle p-3 sm:p-4">
        <p className="type-body">価格を観測 <NumericText className="font-semibold type-numeric" text={count(coverage.observed)} />/{count(coverage.population)}件{coverage.population > 0 && <span className="type-meta text-muted-foreground">（<NumericText text={formatPct(100 * coverage.observed / coverage.population)} />）</span>}{coverage.unresolved > 0 && <span className="block type-meta text-muted-foreground">価格未観測 {count(coverage.unresolved)}件</span>}</p>
      </div>
      <p className="type-meta text-muted-foreground">株価の変化率（配当・売買費用を含まない）。</p>
      <DistributionChart groups={groups} />
      {cashComparison && cashReview && <PriceCashBenchmark observation={observation} comparison={cashComparison} review={cashReview} />}
    </div>
  </SectionCard>
}
