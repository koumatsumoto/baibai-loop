import { lazy, memo, Suspense } from 'react'
import { ChevronRight, CircleAlert } from 'lucide-react'
import { Link } from 'react-router'

import type {
  DashboardView,
  ExecutionView,
  HoldingView,
  ReservationView,
  WarningView,
} from '../api/types'
import { DASHBOARD_UNPUBLISHED_MESSAGE, useDashboard } from '../api/use-dashboard'
import { DashboardRefreshButton, DashboardRefreshFailure } from '../components/DashboardRefresh'
import { PortfolioSecurityIdentity } from '../components/PortfolioSecurityIdentity'
import { InfoHint } from '../components/InfoHint'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { NumericText } from '../components/NumericText'
import { PageShell } from '../components/PageShell'
import { PctBadge } from '../components/PctBadge'
import { SectionCard } from '../components/SectionCard'
import { TradingViewButton } from '../components/TradingViewButton'
import { YenAmount } from '../components/YenAmount'
import { Alert } from '../components/ui/alert'
import { Badge } from '../components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '../components/ui/table'
import { EMPTY, formatHoldingPnlPct, formatPct, formatUnitPriceYen } from '../lib/format'
import { EXECUTION_HISTORY_PATH } from '../lib/nav'
import { ALLOCATION_LABELS, TRADE_SIDE_LABELS } from '../lib/portfolio'
import { tradingViewStockLink } from '../lib/trading-view'
import { cn } from '../lib/utils'

function holdingQuantityNotice(unresolved: boolean): string | null {
  return unresolved ? '保有株数は未照合です。' : null
}

const HINT = {
  allocation: '総資産は台帳上の保有株式の時価・現金・買付予約額の合計です。現金は買付予約分を除き、売却代金は約定時に加算します。受渡後の残高や証券会社の買付余力とは異なる場合があります。累積確定損益は記録済みの売却損益の合計で、税・手数料控除前です。税務上の損益とは異なります。',
  holdings: '評価額と損益は銘柄別・合計別に円単位で丸めます。損益率は丸め前の評価額で計算します。集中度警告は記録済みの銘柄・業種・共通要因に基づき、警告がなくても分散を保証しません。',
  reservations: '買付分だけ現金を予約します。売却代金は約定前の現金に含めません。約定・取消・失効は報告後に反映します。',
} as const

// Keep the totals and holding/return tables available if the optional chart chunk is unavailable.
const AllocationChart = lazy(() => import('../components/AllocationChart').catch(() => ({
  default: () => <p className="absolute inset-x-0 bottom-0 text-center type-meta text-muted-foreground">配分図を読み込めません。金額は内訳で確認できます。</p>,
})))

export function PortfolioAllocationCard({ data }: { data: DashboardView }) {
  const {
    total_capital_yen: total,
    holdings_market_value_yen: holdingsValue,
    available_cash_yen: available,
    reserved_cash_yen: reserved,
    unrealized_pnl_yen: unrealizedPnlYen,
    unrealized_pnl_pct: unrealizedPnlPct,
  } = data
  const allocation = total !== null && holdingsValue !== null && available !== null && reserved !== null
    ? [
        { key: 'holdings', value: holdingsValue, fill: 'var(--chart-1)' },
        { key: 'available', value: available, fill: 'var(--chart-2)' },
        { key: 'reserved', value: reserved, fill: 'var(--chart-3)' },
      ]
    : []
  const hasAllocation = allocation.some((item) => item.value > 0)
  const noAllocation = total === 0 && holdingsValue === 0 && available === 0 && reserved === 0
    && data.holdings.length === 0 && data.valuation_error === null && !data.holding_quantity_unresolved
  const unvaluedHoldings = data.holdings.filter((holding) => holding.market_value_yen === null)
  const hasPnl = data.holdings.length > 0
  const holdingDetail = holdingQuantityNotice(data.holding_quantity_unresolved) ?? (data.holdings.some(holding => holding.quantity_unresolved)
    ? `${data.holdings.length} 銘柄の記録` : `${data.holdings.length} 銘柄を保有`)

  return (
    <Card className="overflow-hidden py-0 shadow-sm">
      <div className="grid min-w-0 lg:grid-cols-[minmax(320px,0.8fr)_1.2fr]">
        <div className="flex min-w-0 flex-col border-b p-5 lg:border-r lg:border-b-0 sm:p-6">
          <CardHeader className="flex flex-row items-center justify-between gap-2 px-0 pb-2">
            <CardTitle aria-level={2} role="heading">資産と損益</CardTitle>
            <InfoHint label="資産と損益">{HINT.allocation}</InfoHint>
          </CardHeader>
          {data.valuation_error !== null && (
            <Alert
              className="mt-2"
              title={data.holding_quantity_unresolved
                ? '全売却後の保有株数を確認できません。'
                : '保有株の評価額を確認できません。'}
              description={data.holding_quantity_unresolved ? data.valuation_error : undefined}
            />
          )}
          {unvaluedHoldings.length > 0 && (
            <p className="mt-2 type-body text-muted-foreground" role="status">
              未評価: {unvaluedHoldings.map((holding) => holding.ticker).join('、')}。総資産・評価損益・資産配分を表示できません。
            </p>
          )}
          <div className="relative mx-auto min-h-[230px] w-full max-w-[360px] flex-1">
            {hasAllocation ? (
              <Suspense fallback={null}>
                <AllocationChart allocation={allocation} />
              </Suspense>
            ) : (
              <div className="grid h-full place-items-center type-body text-muted-foreground">
                {noAllocation ? '配分対象なし' : '配分データなし'}
              </div>
            )}
            {hasAllocation && (
              <div aria-hidden="true" className="pointer-events-none absolute inset-0 grid place-content-center text-center">
                <span className="type-meta text-muted-foreground">総資産</span>
                <YenAmount className="mt-1 text-lg font-semibold" value={total} />
                {hasPnl && (
                  <div className="mt-1.5 grid justify-items-center gap-0.5">
                    <span className="type-meta text-muted-foreground">評価損益</span>
                    <YenAmount
                      className="text-sm font-semibold"
                      tone="pnl"
                      value={unrealizedPnlYen}
                    />
                  </div>
                )}
              </div>
            )}
          </div>
        </div>

        <div className="grid min-w-0 content-center divide-y">
          {[
            { label: '総資産', value: total, priceBased: true, detail: holdingDetail, color: 'bg-foreground' },
            { label: ALLOCATION_LABELS.holdings, value: holdingsValue, priceBased: true, detail: data.deployed_pct === null ? '評価額' : <>総資産の <NumericText text={formatPct(data.deployed_pct)} /></>, color: 'bg-chart-1 ring-1 ring-chart-edge ring-inset' },
            { label: ALLOCATION_LABELS.available, value: available, detail: data.cash_pct === null ? '受渡済み資金とは別' : <>総資産の <NumericText text={formatPct(data.cash_pct)} />・受渡未照合</>, color: 'bg-chart-2 ring-1 ring-chart-edge ring-inset' },
            { label: ALLOCATION_LABELS.reserved, value: reserved, detail: data.reserved_pct === null ? '確保済みの現金' : <>総資産の <NumericText text={formatPct(data.reserved_pct)} /></>, color: 'bg-chart-3 ring-1 ring-chart-edge ring-inset' },
            { label: '評価損益', value: hasPnl ? unrealizedPnlYen : null, priceBased: true, detail: unrealizedPnlPct === null ? '取得原価に対する損益' : <>取得原価比 <NumericText text={formatHoldingPnlPct(unrealizedPnlPct)} /></>, color: null, tone: 'pnl' as const },
            { label: '累積確定損益', value: data.realized_gross_pnl_yen, detail: '税・手数料控除前', color: null, tone: 'pnl' as const, unresolvedLabel: '未確定' },
          ].map((metric) => (
            <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-5 py-5 sm:px-6" key={metric.label}>
              <div className="flex min-w-0 items-center gap-3">
                {/* P&L is not a slice of the allocation chart. */}
                <span className={cn('size-2.5 shrink-0 rounded-sm', metric.color)} aria-hidden="true" />
                <div>
                  <p className="type-body font-medium">{metric.label}</p>
                  <p className="mt-0.5 type-meta text-muted-foreground">{metric.detail}</p>
                </div>
              </div>
              {metric.value === null && metric.unresolvedLabel
                ? <span className="text-muted-foreground shrink-0 type-body font-semibold sm:text-base">{metric.unresolvedLabel}</span>
                : metric.priceBased && metric.value === null && unvaluedHoldings.length > 0
                  ? <span className="shrink-0 type-body font-semibold text-muted-foreground">未評価</span>
                  : <YenAmount className="shrink-0 type-body font-semibold sm:text-base" tone={metric.tone} value={metric.value} />}
            </div>
          ))}
        </div>
      </div>
    </Card>
  )
}

const CONCENTRATION_LABEL = new Map([
  ['portfolio.ticker-concentration', '銘柄集中度'],
  ['portfolio.sector-concentration', '業種集中度'],
  ['portfolio.common_factor-concentration', '共通要因の集中度'],
])

function warningCopy(warning: WarningView) {
  const actual = formatPct(warning.actual_pct)
  const threshold = formatPct(warning.warning_pct)
  const label = CONCENTRATION_LABEL.get(warning.code)
  // 表示上は同じ値でも、警告は丸め前の比率で判定される。
  if (label) {
    return {
      title: `${label} · ${warning.key}`,
      description: <>保有時価＋買付予約額は総資産の<NumericText text={actual} />（目安 <NumericText text={threshold} />）。{actual === threshold ? '丸め前は目安を超過。' : ''}</>,
    }
  }
  if (warning.code === 'portfolio.dry-powder') {
    return {
      title: '現金比率',
      description: <>総資産の<NumericText text={actual} />（目安 <NumericText text={threshold} />）。{actual === threshold ? '丸め前は目安未満。' : ''}買付余力は証券会社で確認してください。</>,
    }
  }
  return {
    title: 'ポートフォリオ確認事項',
    description: <>{warning.key}: <NumericText text={actual} />（目安 <NumericText text={threshold} />）</>,
  }
}

function PortfolioWarnings({ warnings }: { warnings: WarningView[] }) {
  if (warnings.length === 0) return null
  return (
    <div className="border-t bg-warning-surface px-5 py-4 sm:px-6" aria-label="ポートフォリオ確認事項">
      <div className="grid gap-3">
        {warnings.map((warning) => {
          const copy = warningCopy(warning)
          return (
            <div className="flex gap-3 type-body text-warning-ink" key={`${warning.code}-${warning.scope}-${warning.key}`}>
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <strong className="font-medium">{copy.title}</strong>
                  {warning.overridden && <Badge className="border-warning-ink/40 bg-transparent text-warning-ink" variant="outline">確認済み</Badge>}
                </div>
                <p className="mt-0.5 type-meta text-warning-ink/80">{copy.description}</p>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function HoldingsTable({ holdings, warnings, quantityUnresolved: recordedOnly, unrealizedPnlYen, unrealizedPnlPct }: {
  holdings: HoldingView[]
  warnings: WarningView[]
  quantityUnresolved: boolean
  unrealizedPnlYen: number | null
  unrealizedPnlPct: number | null
}) {
  return (
    <SectionCard
      description={recordedOnly ? '保有銘柄・株数は未照合です。' : undefined}
      hint={recordedOnly ? undefined : HINT.holdings}
      meta={(
        <div className="flex min-w-0 flex-wrap items-baseline justify-end gap-x-2 type-meta">
          <Badge variant="secondary">{recordedOnly || holdings.some(holding => holding.quantity_unresolved) ? `表示 ${holdings.length} 行` : `${holdings.length} 銘柄`}</Badge>
          <span className="text-muted-foreground">{recordedOnly ? '記録行の評価損益' : '評価損益 合計'}</span>
          {unrealizedPnlYen === null && holdings.some((holding) => holding.market_value_yen === null)
            ? <span className="font-semibold text-muted-foreground">未評価</span>
            : <YenAmount className="font-semibold" tone="pnl" value={unrealizedPnlYen} />}
          <PctBadge value={unrealizedPnlPct} />
        </div>
      )}
      title={recordedOnly ? '台帳上の保有記録' : '保有銘柄'}
    >
      <Table>
        <TableHeader className="bg-muted/60 type-body">
          <TableRow className="hover:bg-transparent">
            <TableHead className="w-px pl-3 sm:pl-5">銘柄</TableHead>
            <TableHead className="text-right">評価額 / 損益</TableHead>
            <TableHead className="text-right">価格</TableHead>
            <TableHead className="text-right">{recordedOnly ? '記録株数' : '数量'}</TableHead>
            <TableHead className="w-12 pr-5 text-right sm:pr-6"><span className="sr-only">チャート</span></TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {holdings.map((holding) => {
            const averageCostYen = holding.quantity_unresolved || holding.quantity === 0 ? null : holding.deployed_cost_yen / holding.quantity
            const chart = tradingViewStockLink({ market: 'JP', ticker: holding.ticker })
            return (
              <TableRow key={holding.ticker}>
                <TableHead className="h-auto p-2 pl-3 font-normal sm:pl-5" scope="row">
                  <PortfolioSecurityIdentity security={holding} />
                </TableHead>
                <TableCell className="text-right">
                  {holding.market_value_yen === null
                    ? <span className="type-meta text-muted-foreground">未評価</span>
                    : <YenAmount className="type-body font-medium" value={holding.market_value_yen} />}
                  <span className="mt-1 flex items-center justify-end gap-2 type-meta">
                    <YenAmount tone="pnl" value={holding.unrealized_pnl_yen} />
                    <PctBadge value={holding.unrealized_pnl_pct} />
                  </span>
                </TableCell>
                <TableCell className="text-right">
                  <span className="flex items-baseline justify-end gap-2">
                    <span className="sr-only">終値</span>
                    {holding.market_price_yen === null
                      ? <span className="type-meta text-muted-foreground">未評価</span>
                      : <NumericText className="type-body font-medium" text={formatUnitPriceYen(Number(holding.market_price_yen))} />}
                  </span>
                  <span className="mt-1 flex items-baseline justify-end gap-2 type-meta text-muted-foreground">
                    <span>平均取得</span>
                    {holding.quantity_unresolved ? <span>未確定</span> : averageCostYen === null ? EMPTY : <NumericText text={formatUnitPriceYen(averageCostYen)} />}
                  </span>
                </TableCell>
                <TableCell className="text-right type-numeric">
                  {holding.quantity_unresolved && !recordedOnly && <span className="block type-meta text-muted-foreground">記録株数</span>}
                  {holding.quantity.toLocaleString('ja-JP')}
                </TableCell>
                {/* Move 8px of padding on each side into the existing hit area. */}
                <TableCell className={cn('text-right', chart ? 'py-0 pl-0 pr-3 sm:pr-4' : 'pr-5 sm:pr-6')}>
                  <TradingViewButton ticker={holding.ticker} link={chart} />
                </TableCell>
              </TableRow>
            )
          })}
        </TableBody>
      </Table>
      <PortfolioWarnings warnings={warnings} />
    </SectionCard>
  )
}

export function PendingOrdersCard({ reservations, generatedAt }: {
  reservations: ReservationView[]; generatedAt: string
}) {
  // 期限ちょうどから結果の報告が必要。判定に使えるのは端末の現在時刻ではなく集計時刻。
  const generatedTime = Date.parse(generatedAt)
  return <SectionCard hint={HINT.reservations} meta={<Badge variant="secondary">{reservations.length} 件</Badge>} title="注文状況">
    <Table>
      <TableHeader className="bg-muted/60 type-body"><TableRow className="hover:bg-transparent">
        <TableHead className="pl-3 sm:pl-5">銘柄</TableHead>
        <TableHead className="text-right">残数量 / 指値</TableHead>
        <TableHead className="text-right">予約額</TableHead>
        <TableHead className="pr-5 text-right sm:pr-6">期限</TableHead>
      </TableRow></TableHeader>
      <TableBody>{reservations.map((reservation) => <TableRow key={reservation.reservation_id}>
        <TableCell className="pl-3 sm:pl-5">
          <div className="grid gap-0.5">
            <div className="flex flex-wrap items-baseline gap-x-2 pl-1 type-meta whitespace-normal">
              <span>{TRADE_SIDE_LABELS[reservation.side]}</span>
              {reservation.route_label && <span className="text-muted-foreground">{reservation.route_label}</span>}
            </div>
            <PortfolioSecurityIdentity security={reservation} />
          </div>
        </TableCell>
        <TableCell className="text-right">
          <span className="type-numeric">{reservation.remaining_quantity.toLocaleString('ja-JP')}</span>{' '}
          <span className="ml-2 type-meta text-muted-foreground">× <NumericText text={formatUnitPriceYen(Number(reservation.price_guard_yen))} /></span>
        </TableCell>
        <TableCell className="text-right">{reservation.side === 'sell' ? '—' : <YenAmount className="type-body font-medium" value={reservation.reserved_yen} />}</TableCell>
        <TableCell className="pr-5 text-right type-meta sm:pr-6">
          {reservation.expiry_label ?? '未指定'}
          {reservation.expires_at !== null && Date.parse(reservation.expires_at) <= generatedTime && (
            <span className="mt-1 block whitespace-normal type-meta text-muted-foreground">期限経過・結果未確認</span>
          )}
        </TableCell>
      </TableRow>)}</TableBody>
    </Table>
  </SectionCard>
}

function ExecutionHistorySummary({ executions }: { executions: ExecutionView[] | null }) {
  if (executions === null) return <p className="type-body text-muted-foreground" role="alert">約定履歴を読み込めません。</p>

  // The dashboard publishes the ledger executions newest first.
  const latest = executions[0]?.occurred_on
  return (
    <Card className="gap-0 py-0 shadow-sm">
      <Link
        className="flex min-h-11 items-center justify-between gap-3 rounded-xl px-5 py-3 hover:bg-muted focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:px-6"
        to={EXECUTION_HISTORY_PATH}
      >
        <span>
          <span className="block type-heading">約定履歴</span>
          <span className="mt-0.5 block type-meta text-muted-foreground">
            {executions.length.toLocaleString('ja-JP')}件
            {latest && <> · 最新 <time className="type-numeric" dateTime={latest}>{latest}</time></>}
          </span>
        </span>
        <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
      </Link>
    </Card>
  )
}

const PortfolioSection = memo(function PortfolioSection({ data, executions }: { data: DashboardView; executions: ExecutionView[] | null }) {
  if (data.ledger_error !== null) {
    return <Alert title="資産状況を読み込めません。" />
  }
  if (!data.ledger_exists) {
    return <Card className="border-dashed shadow-none"><CardContent className="py-8 text-center type-body text-muted-foreground">資産台帳がありません。</CardContent></Card>
  }
  // The warning decision is already made on the raw ratio; display the same cash percentage as the overview.
  const displayedWarnings = data.warnings.map(warning =>
    warning.code === 'portfolio.dry-powder' && data.cash_pct !== null
      ? { ...warning, actual_pct: data.cash_pct }
      : warning
  )
  return (
    <>
      <PortfolioAllocationCard data={data} />
      {data.holdings.length > 0 ? (
        <HoldingsTable holdings={data.holdings} unrealizedPnlYen={data.unrealized_pnl_yen} unrealizedPnlPct={data.unrealized_pnl_pct} quantityUnresolved={data.holding_quantity_unresolved} warnings={displayedWarnings} />
      ) : (
        <Card className="gap-0 overflow-hidden border-dashed py-0 shadow-none">
          <CardContent className="py-8 text-center type-body text-muted-foreground">
            {holdingQuantityNotice(data.holding_quantity_unresolved) ?? '保有銘柄はありません。'}
          </CardContent>
          <PortfolioWarnings warnings={displayedWarnings} />
        </Card>
      )}
      {data.reservations.length > 0 && <PendingOrdersCard reservations={data.reservations} generatedAt={data.generated_at} />}
      <ExecutionHistorySummary executions={executions} />
    </>
  )
})

export function DashboardPage() {
  const { data, executions, error } = useDashboard()

  return (
    <PageShell title="資産状況" action={<DashboardRefreshButton />}>
      {data === null && error === null && <LoadingIndicator label="資産状況を読み込んでいます" />}
      {data === null && (error === DASHBOARD_UNPUBLISHED_MESSAGE ? (
        <p className="type-body text-muted-foreground" role="status">資産状況は{DASHBOARD_UNPUBLISHED_MESSAGE}</p>
      ) : error !== null && (
        <Alert title="資産・保有・未約定注文を読み込めません" description={error} />
      ))}
      <DashboardRefreshFailure />
      {data && <PortfolioSection data={data} executions={executions} />}
    </PageShell>
  )
}
