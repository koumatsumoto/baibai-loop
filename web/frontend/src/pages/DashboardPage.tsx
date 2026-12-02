import { useEffect, useMemo, useState } from 'react'
import { CircleAlert } from 'lucide-react'
import { Pie, PieChart, ResponsiveContainer, Tooltip, type TooltipContentProps } from 'recharts'

import { fetchJson } from '../api/client'
import type {
  DashboardView,
  HoldingView,
  OutcomesView,
  PortfolioOutcomeView,
  ReservationView,
  WarningView,
} from '../api/types'
import { InfoHint } from '../components/InfoHint'
import { LoadingPage } from '../components/LoadingIndicator'
import { PageShell } from '../components/PageShell'
import { PctBadge } from '../components/PctBadge'
import { SectionCard } from '../components/SectionCard'
import { TradingViewButton } from '../components/TradingViewButton'
import { TradingViewWatchlistExportButton } from '../components/TradingViewWatchlistExportButton'
import { YenAmount } from '../components/YenAmount'
import { Alert, AlertDescription, AlertTitle } from '../components/ui/alert'
import { Badge } from '../components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '../components/ui/table'
import { EMPTY, formatJstDateTime, formatPct, formatUnitPriceYen, formatYen } from '../lib/format'
import { cn } from '../lib/utils'

function holdingQuantityNotice(unresolved: boolean): string | null {
  return unresolved ? '保有株数は未照合です。' : null
}

const HINT = {
  allocation: '台帳で未予約の現金と、これまでの判断が実際に効いているかを 1 か所で確かめる。売却代金は約定時に計上し、受渡済み資金や証券会社の発注可能額とは照合していない。配分は判断材料であり、比率を目安へ近づけること自体は目的ではない。',
  holdings: '保有中の各銘柄の取得原価・保存終値・評価損益。未評価とゼロを区別して示す。各銘柄と合計はそれぞれ円に丸めるため、表示額を足すと合計と異なる場合がある。損益率には丸め前の評価額を使う。',
  reservations: '報告済みの未約定注文。買付だけ資金を予約し、売付の見込代金は現金に加えません。約定・取消・失効は次の明示報告で更新します。',
  outcomes: '記録済みの税・費用を反映した return を、同じ期間の配当込み TOPIX と比べた結果。未報告の税・費用は含まない。短期の数字で方針を変えるためではなく、見積りが実現と合っているかを年単位で確かめるために置いている。',
} as const

const allocationLabels: Record<string, string> = {
  holdings: '保有株式',
  available: '現金',
  reserved: '予約',
}

export function AllocationTooltip({ active, payload }: Pick<TooltipContentProps, 'active' | 'payload'>) {
  if (!active || !payload?.length) return null
  const rows = payload.flatMap(({ type, name, value }) =>
    type !== 'none' && name && typeof value === 'number' && Number.isFinite(value)
      ? [{ name: String(name), value }]
      : [],
  )
  if (rows.length === 0) return null
  return (
    <div className="grid min-w-32 items-start gap-1.5 rounded-lg border border-border/50 bg-background px-2.5 py-1.5 text-xs shadow-xl">
      {rows.map(({ name, value }, index) => (
        <div className="flex w-full min-w-40 items-center justify-between gap-4" key={index}>
          <span className="text-muted-foreground">{allocationLabels[name] ?? name}</span>
          <span className="font-mono font-medium tabular-nums">{formatYen(value)}</span>
        </div>
      ))}
    </div>
  )
}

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
        { key: 'holdings', name: '保有株式', value: holdingsValue, fill: 'var(--chart-1)' },
        { key: 'available', name: allocationLabels.available, value: available, fill: 'var(--chart-2)' },
        { key: 'reserved', name: '予約', value: reserved, fill: 'var(--chart-3)' },
      ]
    : []
  const hasAllocation = allocation.some((item) => item.value > 0)
  const unvaluedHoldings = data.holdings.filter((holding) => holding.market_value_yen === null)
  const hasPnl = data.holdings.length > 0
  const holdingDetail = data.ledger_exists
    ? holdingQuantityNotice(data.holding_quantity_unresolved) ?? `${data.holdings.length} 銘柄を保有`
    : '台帳なし'

  return (
    <Card className="overflow-hidden py-0 shadow-sm">
      <div className="grid min-w-0 lg:grid-cols-[minmax(320px,0.8fr)_1.2fr]">
        <div className="flex min-w-0 flex-col border-b p-5 lg:border-r lg:border-b-0 sm:p-6">
          <CardHeader className="flex flex-row items-center gap-1.5 px-0 pb-2">
            <CardTitle aria-level={2} className="text-base" role="heading">資産と損益</CardTitle>
            <InfoHint label="資産と損益">{HINT.allocation}</InfoHint>
          </CardHeader>
          {data.valuation_as_of !== null && (
            <p className="text-xs text-muted-foreground">
              {data.holdings.some(holding => holding.market_price_as_of !== data.valuation_as_of)
                ? '株価基準（銘柄別・最古）' : '株価基準'} {data.valuation_as_of.slice(0, 10)}
            </p>
          )}
          {data.valuation_error !== null && (
            <Alert className="mt-2">
              <CircleAlert />
              <AlertTitle>{data.holding_quantity_unresolved === true
                ? '全売却後の保有株数を確認できません。台帳の現金・未約定注文は表示しています。'
                : '市場評価を読み込めません。台帳に記録された情報は表示しています。'}</AlertTitle>
              <AlertDescription>{data.valuation_error}</AlertDescription>
            </Alert>
          )}
          {unvaluedHoldings.length > 0 && (
            <p className="mt-2 text-sm leading-relaxed text-muted-foreground" role="status">
              一部の保有株式が未評価のため、総資産・評価損益・資産配分を表示できません。未評価: {unvaluedHoldings.map((holding) => holding.ticker).join('、')}
            </p>
          )}
          <div className="relative mx-auto min-h-[230px] w-full max-w-[360px] flex-1">
            {hasAllocation ? (
              <div className="flex h-full w-full aspect-video justify-center text-xs [&_.recharts-layer]:outline-hidden [&_.recharts-sector]:outline-hidden [&_.recharts-surface]:outline-hidden">
                <ResponsiveContainer initialDimension={{ width: 320, height: 200 }}>
                  <PieChart accessibilityLayer>
                    <Tooltip content={AllocationTooltip} />
                    <Pie data={allocation} dataKey="value" innerRadius={80} isAnimationActive={false} nameKey="key" outerRadius={100} paddingAngle={2} stroke="var(--chart-edge)" strokeLinejoin="round" strokeWidth={1} />
                  </PieChart>
                </ResponsiveContainer>
              </div>
            ) : (
              <div className="grid h-full place-items-center text-sm text-muted-foreground">配分データなし</div>
            )}
            {hasAllocation && (
              <div className="pointer-events-none absolute inset-0 grid place-content-center text-center">
                <span className="text-xs text-muted-foreground">総資産</span>
                <YenAmount className="mt-1 text-lg font-semibold tracking-tight" value={data.total_capital_yen} />
                {hasPnl && (
                  <div className="mt-1.5 grid justify-items-center gap-0.5">
                    <span className="text-[11px] text-muted-foreground">評価損益</span>
                    <YenAmount
                      className="text-sm font-semibold"
                      sign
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
            { label: '総資産', value: data.total_capital_yen, detail: holdingDetail, color: 'bg-foreground', tone: 'plain' as const, sign: false },
            { label: '保有株式', value: data.holdings_market_value_yen, detail: data.deployed_pct === null ? '評価額' : `総資産の ${formatPct(data.deployed_pct)}`, color: 'bg-chart-1 ring-1 ring-chart-edge ring-inset', tone: 'plain' as const, sign: false },
            { label: allocationLabels.available, value: data.available_cash_yen, detail: data.cash_pct === null ? '受渡済み資金とは別' : `総資産の ${formatPct(data.cash_pct)}・受渡未照合`, color: 'bg-chart-2 ring-1 ring-chart-edge ring-inset', tone: 'plain' as const, sign: false },
            { label: '予約', value: data.reserved_cash_yen, detail: data.reserved_pct === null ? '確保済みの現金' : `総資産の ${formatPct(data.reserved_pct)}`, color: 'bg-chart-3 ring-1 ring-chart-edge ring-inset', tone: 'plain' as const, sign: false },
            { label: '評価損益', value: hasPnl ? unrealizedPnlYen : null, detail: unrealizedPnlPct === null ? '取得原価に対する損益' : `取得原価比 ${formatPct(unrealizedPnlPct, { sign: true })}`, color: null, tone: 'pnl' as const, sign: true },
            { label: '累積確定損益', value: data.realized_gross_pnl_yen, detail: '台帳開始以来の売却損益・税／手数料控除前', color: null, tone: 'pnl' as const, sign: true },
          ].map((metric) => (
            <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-5 py-5 sm:px-6" key={metric.label}>
              <div className="flex min-w-0 items-center gap-3">
                {/* P&L is not a slice of the allocation chart. */}
                <span className={cn('size-2.5 shrink-0 rounded-sm', metric.color)} aria-hidden="true" />
                <div>
                  <p className="text-sm font-medium">{metric.label}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">{metric.detail}</p>
                </div>
              </div>
              {metric.value === null && unvaluedHoldings.length > 0 && ['総資産', '保有株式', '評価損益'].includes(metric.label)
                ? <span className="shrink-0 text-sm font-semibold text-muted-foreground">未評価</span>
                : <YenAmount className="shrink-0 text-sm font-semibold tracking-tight sm:text-base" sign={metric.sign} tone={metric.tone} value={metric.value} />}
            </div>
          ))}
        </div>
      </div>
    </Card>
  )
}

function warningCopy(warning: WarningView) {
  const actual = formatPct(warning.actual_pct, { digits: 2 })
  const threshold = formatPct(warning.warning_pct, { digits: 2 })
  const concentration = `保有時価と買付予約額を合わせた総資産比：${actual}（目安 ${threshold}）。丸め前の比率で目安を上回っています。`
  if (warning.code === 'portfolio.ticker-concentration') {
    return {
      title: `銘柄集中度 · ${warning.key}`,
      description: concentration,
    }
  }
  if (warning.code === 'portfolio.sector-concentration') {
    return {
      title: `業種集中度 · ${warning.key}`,
      description: `${concentration}同業種への追加購入時に確認してください。`,
    }
  }
  if (warning.code === 'portfolio.common_factor-concentration') {
    return {
      title: `共通要因の集中度 · ${warning.key}`,
      description: `${concentration}同じリスク要因への追加投資時に確認してください。`,
    }
  }
  if (warning.code === 'portfolio.dry-powder') {
    return {
      title: '台帳の未予約現金',
      description: `未予約現金の総資産比：${actual}（目安 ${threshold}）。丸め前の比率で目安を下回っています。新規購入前に証券会社の発注可能額を確認してください。`,
    }
  }
  return {
    title: 'ポートフォリオ確認事項',
    description: `${warning.key}: ${actual}（目安 ${threshold}）`,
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
            <div className="flex gap-3 text-sm text-warning-ink" key={`${warning.code}-${warning.scope}-${warning.key}`}>
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <strong className="font-medium">{copy.title}</strong>
                  {warning.overridden && <Badge className="border-warning-ink/40 bg-transparent text-warning-ink" variant="outline">確認済み</Badge>}
                </div>
                <p className="mt-0.5 text-xs leading-relaxed text-warning-ink/80">{copy.description}</p>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function HoldingsTable({ holdings, warnings, ledgerAsOf = null, quantityUnresolved, unrealizedPnlYen, unrealizedPnlPct }: {
  holdings: HoldingView[]
  warnings: WarningView[]
  ledgerAsOf?: string | null
  quantityUnresolved: boolean
  unrealizedPnlYen: number | null
  unrealizedPnlPct: number | null
}) {
  const quantityNotice = holdingQuantityNotice(quantityUnresolved)
  const recordedOnly = quantityNotice !== null
  const marketPriceAsOf = useMemo(() => {
    const values = Array.from(new Set(holdings.map((holding) => holding.market_price_as_of)))
    return values.length === 1 ? values[0] : null
  }, [holdings])

  return (
    // The asset card states the shared valuation basis. Per-row dates show a mixed basis.
    <SectionCard
      description={quantityNotice === null ? undefined : `${quantityNotice} 実際の保有銘柄・株数を確定した一覧ではありません。`}
      hint={recordedOnly ? undefined : HINT.holdings}
      meta={(
        <div className="flex flex-wrap items-center justify-end gap-3">
          <div className="flex flex-wrap items-baseline justify-end gap-x-2 text-xs">
            <Badge variant="secondary">{recordedOnly ? `表示 ${holdings.length} 行` : `${holdings.length} 銘柄`}</Badge>
            <span className="text-muted-foreground">{recordedOnly ? '記録行の評価損益' : '評価損益 合計'}</span>
            {unrealizedPnlYen === null && holdings.some((holding) => holding.market_value_yen === null)
              ? <span className="font-semibold text-muted-foreground">未評価</span>
              : <YenAmount className="font-semibold" sign tone="pnl" value={unrealizedPnlYen} />}
            <PctBadge className="text-xs" tone="pnl" value={unrealizedPnlPct} />
          </div>
          <div className="flex flex-col items-end gap-1">
            <TradingViewWatchlistExportButton
              filename={`${recordedOnly ? 'recorded-holdings' : 'holdings'}${ledgerAsOf ? `-${ledgerAsOf.slice(0, 10)}` : ''}-tradingview.txt`}
              label={recordedOnly ? '表示中の銘柄のみをTradingView用TXTに出力' : '保有銘柄をTradingView用TXTに出力'}
              tickers={holdings.map((holding) => holding.ticker)}
            />
            <a className="text-xs text-muted-foreground underline" href="https://www.tradingview.com/support/solutions/43000487233-how-to-import-or-export-a-watchlist/" rel="noopener noreferrer" target="_blank">TradingViewでの取り込み方法</a>
          </div>
        </div>
      )}
      title={recordedOnly ? '台帳上の保有記録' : '保有銘柄'}
    >
      <Table>
        <TableHeader className="bg-muted/60">
          <TableRow className="hover:bg-transparent">
            <TableHead className="pl-5 sm:pl-6">銘柄</TableHead>
            <TableHead>sector</TableHead>
            <TableHead className="text-right">{recordedOnly ? '記録株数' : '数量'}</TableHead>
            <TableHead className="text-right">取得 / 保存終値</TableHead>
            <TableHead className="text-right">評価額 / 損益</TableHead>
            <TableHead className="w-12 pr-5 text-right sm:pr-6"><span className="sr-only">チャート</span></TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {holdings.map((holding) => {
            const averageCostYen = holding.quantity === 0 ? null : holding.deployed_cost_yen / holding.quantity
            return (
              <TableRow key={holding.ticker}>
                <TableCell className="pl-5 sm:pl-6">
                  <span className="font-mono font-semibold text-foreground">{holding.ticker}</span>
                  <span className="mt-1 block max-w-44 truncate text-xs text-muted-foreground">{holding.company_name ?? '—'}</span>
                </TableCell>
                <TableCell className="text-muted-foreground">{holding.sector}</TableCell>
                <TableCell className="text-right font-mono tabular-nums">{holding.quantity.toLocaleString('ja-JP')}</TableCell>
                <TableCell className="text-right">
                  <span className="flex items-baseline justify-end gap-2 font-mono text-sm tabular-nums text-muted-foreground"><span className="text-[10px] font-medium">取得</span>{averageCostYen === null ? EMPTY : formatUnitPriceYen(averageCostYen)}</span>
                  <span className="mt-1 flex items-baseline justify-end gap-2 font-mono text-sm font-medium tabular-nums"><span className="text-[10px] font-medium text-muted-foreground">保存終値</span>{holding.market_price_yen === null ? '未評価' : formatUnitPriceYen(Number(holding.market_price_yen))}</span>
                  {marketPriceAsOf === null && holding.market_price_as_of !== null && (
                    <span className="mt-1 flex items-center justify-end gap-1 text-xs text-muted-foreground">株価基準 <time dateTime={holding.market_price_as_of}>{holding.market_price_as_of.slice(0, 10)}</time></span>
                  )}
                </TableCell>
                <TableCell className="text-right">
                  {holding.market_value_yen === null
                    ? <span className="text-sm font-medium text-muted-foreground">未評価</span>
                    : <YenAmount className="text-sm font-medium" value={holding.market_value_yen} />}
                  <span className="mt-1 flex items-center justify-end gap-2 text-xs">
                    <YenAmount sign tone="pnl" value={holding.unrealized_pnl_yen} />
                    <PctBadge className="text-xs" tone="pnl" value={holding.unrealized_pnl_pct} />
                  </span>
                </TableCell>
                <TableCell className="pr-5 text-right sm:pr-6"><TradingViewButton ticker={holding.ticker} /></TableCell>
              </TableRow>
            )
          })}
        </TableBody>
      </Table>
      <PortfolioWarnings warnings={warnings} />
    </SectionCard>
  )
}

const STATUS_LABEL = new Map([
  ['active', '進行中'],
  ['completed', '完了'],
  ['resolved', '評価済み'],
  ['unresolved', '未確定'],
])

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function recordRows(value: unknown): boolean {
  return Array.isArray(value) && value.every(record)
}

function returnOrNull(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}

function outcomeRow(value: unknown): value is PortfolioOutcomeView {
  return record(value)
    && typeof value.outcome_id === 'string'
    && typeof value.horizon === 'string'
    && typeof value.period_start_date === 'string'
    && typeof value.period_end_date === 'string'
    && typeof value.status === 'string'
    && (value.reason === null || typeof value.reason === 'string')
    && returnOrNull(value.portfolio_twr_pct)
    && returnOrNull(value.benchmark_cumulative_return_pct)
}

function readOutcomesView(value: unknown): OutcomesView {
  // A successful HTTP response can still carry the wrong materialized view.
  // Check the display shape only; the store still owns outcome validity.
  if (!record(value)
    || (value.error !== null && typeof value.error !== 'string')
    || !Array.isArray(value.outcomes) || !value.outcomes.every(outcomeRow)) {
    throw new Error('保存済み運用成績の表示データが不正です。')
  }
  return { error: value.error, outcomes: value.outcomes }
}

export function OutcomeCard({ outcomes }: { outcomes: PortfolioOutcomeView[] }) {
  return (
    <SectionCard
      description="保存した比較期間の成績です。資産・保有欄の生成時刻とは別です。記録済みの税・費用を反映したポートフォリオと配当込み TOPIX を比較し、未報告分は含みません。"
      hint={HINT.outcomes}
      meta={<Badge variant="secondary">{outcomes.length} 件</Badge>}
      title="運用成績"
    >
      {outcomes.length === 0 ? (
        <p className="py-8 text-center text-sm text-muted-foreground">運用成績はまだありません。</p>
      ) : (
        <div className="divide-y">
          {outcomes.map((item) => (
            <div className="grid gap-1.5 px-5 py-3 sm:px-6" key={item.outcome_id}>
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
                <span className="font-medium">
                  {item.horizon} · <time dateTime={item.period_start_date}>{item.period_start_date}</time> ～ <time dateTime={item.period_end_date}>{item.period_end_date}</time>
                </span>
                <Badge variant="outline">{STATUS_LABEL.get(item.status) ?? item.status}</Badge>
              </div>
              <p className="break-all text-xs text-muted-foreground">{item.outcome_id}</p>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
                <span>ポート TWR <PctBadge className="text-xs" value={item.portfolio_twr_pct} /></span>
                <span>ベンチマーク <PctBadge className="text-xs" value={item.benchmark_cumulative_return_pct} /></span>
              </div>
              {item.reason && <p className="text-xs text-muted-foreground">{item.reason}</p>}
            </div>
          ))}
        </div>
      )}
    </SectionCard>
  )
}

export function PendingOrdersCard({ reservations, generatedAt }: {
  reservations: ReservationView[]; generatedAt: string
}) {
  // The view cannot report changes after it was generated. Compare recorded instants,
  // not the browser clock or the broker's human-readable expiry label.
  const generatedTime = Date.parse(generatedAt)
  return <SectionCard hint={HINT.reservations} meta={<Badge variant="secondary">{reservations.length} 件</Badge>} title="未約定注文">
    <Table>
      <TableHeader className="bg-muted/60"><TableRow className="hover:bg-transparent">
        <TableHead className="pl-5 sm:pl-6">銘柄</TableHead>
        <TableHead className="text-right">数量 / 指値</TableHead>
        <TableHead className="text-right">予約額</TableHead>
        <TableHead className="pr-5 text-right sm:pr-6">期限</TableHead>
      </TableRow></TableHeader>
      <TableBody>{reservations.map((reservation) => <TableRow key={reservation.reservation_id}>
        <TableCell className="pl-5 sm:pl-6">
          <span className="mr-2">{reservation.side === 'sell' ? '売' : '買'}</span>
          <span className="font-mono font-semibold text-foreground">{reservation.ticker}</span>
          {reservation.route_label && <span className="ml-2 text-xs text-muted-foreground">{reservation.route_label}</span>}
        </TableCell>
        <TableCell className="text-right font-mono tabular-nums">
          {reservation.remaining_quantity.toLocaleString('ja-JP')} 株
          <span className="ml-2 text-xs text-muted-foreground">× {formatUnitPriceYen(Number(reservation.price_guard_yen))}</span>
        </TableCell>
        <TableCell className="text-right">{reservation.side === 'sell' ? '—' : <YenAmount className="font-medium" value={reservation.reserved_yen} />}</TableCell>
        <TableCell className="pr-5 text-right sm:pr-6">
          {reservation.expiry_label ?? '未指定'}
          {reservation.expires_at !== null && Date.parse(reservation.expires_at) < generatedTime && (
            <span className="mt-1 block whitespace-normal text-xs text-muted-foreground">期限経過・結果未確認</span>
          )}
        </TableCell>
      </TableRow>)}</TableBody>
    </Table>
  </SectionCard>
}

export function DashboardPage() {
  const [data, setData] = useState<DashboardView | null>(null)
  const [outcomes, setOutcomes] = useState<OutcomesView | null>(null)
  const [outcomesError, setOutcomesError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    fetchJson<DashboardView>('/api/dashboard', { signal: controller.signal })
      .then(value => {
        if (controller.signal.aborted) return
        // Absent flags or collections are not an empty ledger; reject this view before rendering it.
        if (!record(value) || typeof value.ledger_exists !== 'boolean'
          || !recordRows(value.holdings) || !recordRows(value.reservations) || !recordRows(value.warnings)
          || typeof value.holding_quantity_unresolved !== 'boolean'
          || !returnOrNull(value.realized_gross_pnl_yen)
          || !returnOrNull(value.unrealized_pnl_yen) || !returnOrNull(value.unrealized_pnl_pct)) {
          throw new Error('資産状況の表示データが不正です。')
        }
        setData(value)
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return
        setError(reason instanceof Error ? reason.message : '資産状況を読み込めませんでした')
      })
    fetchJson<unknown>('/api/outcomes', { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setOutcomes(readOutcomesView(value)) })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return
        setOutcomesError(reason instanceof Error ? reason.message : '運用成績を読み込めませんでした')
      })
    return () => controller.abort()
  }, [])

  if (data === null && error === null && outcomes === null && outcomesError === null) {
    return <LoadingPage label="資産状況を読み込んでいます" />
  }
  return (
    <PageShell lead="株価・評価額は表示の基準日の保存終値に基づきます。リアルタイム価格ではありません。" meta={data && (
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>資産・保有・未約定注文の表示データ生成 <time dateTime={data.generated_at}>{formatJstDateTime(data.generated_at)} JST</time></span>
        {data.ledger_as_of !== null && <span>台帳最終記録 <time dateTime={data.ledger_as_of}>{formatJstDateTime(data.ledger_as_of)} JST</time></span>}
      </div>
    )} title="資産状況">
      {data === null && error === null && <p className="text-sm text-muted-foreground" role="status">資産状況を読み込んでいます</p>}
      {error !== null && (
        <Alert><CircleAlert /><AlertTitle>資産・保有・未約定注文を読み込めません</AlertTitle><AlertDescription>{error}</AlertDescription></Alert>
      )}
      {data !== null && data.ledger_error !== null && (
        <Alert><CircleAlert /><AlertTitle>台帳を読み込めません。資産・保有・未約定注文を確認できません。</AlertTitle><AlertDescription>{data.ledger_error}</AlertDescription></Alert>
      )}

      {data !== null && data.ledger_error === null && <PortfolioAllocationCard data={data} />}

      {data !== null && data.ledger_error === null && (!data.ledger_exists ? (
        <Card className="border-dashed shadow-none"><CardContent className="py-8 text-center text-sm text-muted-foreground">portfolio ledger がありません。</CardContent></Card>
      ) : data.holdings.length > 0 ? (
        <HoldingsTable holdings={data.holdings} unrealizedPnlYen={data.unrealized_pnl_yen} unrealizedPnlPct={data.unrealized_pnl_pct} ledgerAsOf={data.ledger_as_of} quantityUnresolved={data.holding_quantity_unresolved} warnings={data.warnings} />
      ) : (
        <Card className="gap-0 overflow-hidden border-dashed py-0 shadow-none">
          <CardContent className="py-8 text-center text-sm text-muted-foreground">
            {holdingQuantityNotice(data.holding_quantity_unresolved) ?? '保有銘柄はありません。'}
          </CardContent>
          <PortfolioWarnings warnings={data.warnings} />
        </Card>
      ))}

      {data !== null && data.ledger_error === null && data.reservations.length > 0 && <PendingOrdersCard reservations={data.reservations} generatedAt={data.generated_at} />}

      {outcomesError !== null
        ? <Alert><CircleAlert /><AlertTitle>運用成績を読み込めません</AlertTitle><AlertDescription>{outcomesError}</AlertDescription></Alert>
        : outcomes && (outcomes.error !== null
          ? <Alert><CircleAlert /><AlertTitle>運用成績を読み込めません</AlertTitle><AlertDescription>{outcomes.error}</AlertDescription></Alert>
          : <OutcomeCard outcomes={outcomes.outcomes} />)}
    </PageShell>
  )
}
