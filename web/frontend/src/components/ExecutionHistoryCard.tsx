import type { ReactNode } from 'react'

import type { ExecutionView } from '../api/types'
import { formatGroupedDecimal } from '../lib/format'
import { pnlTone, TRADE_SIDE_LABELS } from '../lib/portfolio'
import { cn } from '../lib/utils'
import { NumericText } from './NumericText'
import { PortfolioResearchLink } from './PortfolioSecurityIdentity'
import { PctBadge } from './PctBadge'
import { YenAmount } from './YenAmount'
import { Badge } from './ui/badge'
import { Card, CardDisclosureSummary } from './ui/card'

function ExecutionMetric({ label, children, className }: { label: string; children: ReactNode; className?: string }) {
  return (
    <div className={cn('grid min-w-0 grid-cols-[4.25rem_minmax(0,1fr)] content-start items-baseline gap-x-2 md:grid-cols-1', className)}>
      <dt className="type-meta text-muted-foreground md:text-right">{label}</dt>
      <dd className="min-w-0 text-right type-body type-numeric">{children}</dd>
    </div>
  )
}

export function ExecutionHistoryCard({ executions }: { executions: ExecutionView[] }) {
  const disclosureCounts = new Map<string, number>()
  for (const item of executions) {
    if (item.side !== 'sell' || item.purchase_lots.length === 0) continue
    const group = `${item.occurred_on}:${item.ticker}`
    disclosureCounts.set(group, (disclosureCounts.get(group) ?? 0) + 1)
  }
  return (
    <Card className="gap-0 overflow-hidden py-0 shadow-sm">
      {executions.length === 0 ? <p className="py-6 text-center type-body text-muted-foreground">約定の記録はありません。</p> : (
        <ol className="divide-y">
          {executions.map((item, index) => {
            const buy = item.side === 'buy'
            const group = `${item.occurred_on}:${item.ticker}`
            // Consumed lot costs already reflect splits and partial sales.
            const purchaseCost = item.purchase_lots.reduce((total, lot) => total + lot.cost_yen, 0)
            const realizedPnlPct = item.gross_pnl_yen === null || purchaseCost === 0
              ? null : item.gross_pnl_yen * 100 / purchaseCost
            return (
              <li className="grid min-w-0 gap-1.5 p-3 wrap-anywhere" key={`${group}:${index}`}>
                <dl className="grid min-w-0 gap-1.5 md:grid-cols-[minmax(0,1.6fr)_repeat(4,minmax(0,1fr))] md:gap-x-3">
                  <div>
                    <dt className="sr-only">銘柄</dt>
                    <dd className="grid min-w-0 justify-items-start gap-1">
                      <Badge className={pnlTone(buy ? null : item.gross_pnl_yen)} variant="outline">{TRADE_SIDE_LABELS[item.side]}</Badge>
                      <PortfolioResearchLink ticker={item.ticker} className="gap-1">
                        <span className="type-heading text-foreground underline decoration-muted-foreground underline-offset-2">{item.company_name || item.ticker}</span>
                        {item.company_name && <span className="type-meta type-numeric text-muted-foreground">{item.ticker}</span>}
                      </PortfolioResearchLink>
                    </dd>
                  </div>
                  <ExecutionMetric label={`${TRADE_SIDE_LABELS[item.side]}単価`}><NumericText className="font-medium" text={`${formatGroupedDecimal(item.price_yen)}円`} /></ExecutionMetric>
                  <ExecutionMetric label="数量">{item.quantity.toLocaleString('ja-JP')}</ExecutionMetric>
                  {!buy && (
                    <ExecutionMetric label="損益">
                      {item.gross_pnl_yen === null
                        ? <span className="type-meta text-muted-foreground">未確定</span>
                        : <YenAmount className="font-medium" tone="pnl" value={item.gross_pnl_yen} />}
                    </ExecutionMetric>
                  )}
                  <ExecutionMetric className={buy ? 'md:col-span-2' : undefined} label="約定日">
                    <time className="type-meta type-numeric text-muted-foreground" dateTime={item.occurred_on}>{item.occurred_on}</time>
                  </ExecutionMetric>
                </dl>
                {!buy && item.purchase_lots.length > 0 && (
                  // A different sale may replace this position on refresh. Only
                  // reuse native disclosure state while the shown economics match.
                  <details className="type-meta text-muted-foreground" key={JSON.stringify([
                    item.price_yen, item.quantity, item.gross_pnl_yen,
                    item.purchase_lots.map(lot => [lot.occurred_on, lot.price_yen, lot.quantity, lot.cost_yen, lot.converted]),
                  ])}>
                    <CardDisclosureSummary>買付明細<span className="sr-only">（{item.ticker}、{item.occurred_on}{(disclosureCounts.get(group) ?? 0) > 1 && `、一覧${index + 1}件目`}）</span></CardDisclosureSummary>
                    <ul className="grid gap-1 border-l-2 pl-3">
                      {item.purchase_lots.map((lot, lotIndex) => {
                        const quantity = lot.quantity.split('/').map(formatGroupedDecimal).join('/')
                        return (
                          <li className="flex flex-wrap items-baseline gap-x-3 gap-y-1" key={`${lot.occurred_on}:${lotIndex}`}>
                            <time className="type-numeric" dateTime={lot.occurred_on}>{lot.occurred_on}</time>
                            <span>数量 {lot.quantity.includes('/') ? <span className="type-numeric">{quantity}</span> : <NumericText text={quantity} />}{lot.converted && '（売却時換算）'}</span>
                            <span>買付単価 <NumericText text={`${formatGroupedDecimal(lot.price_yen)}円`} />{lot.converted && '（買付時）'}</span>
                            {lot.converted && <span>取得額 <YenAmount value={lot.cost_yen} /></span>}
                          </li>
                        )
                      })}
                    </ul>
                    {realizedPnlPct !== null && <p className="mt-2 pl-3">損益率（取得額比） <PctBadge value={realizedPnlPct} /></p>}
                  </details>
                )}
              </li>
            )
          })}
        </ol>
      )}
    </Card>
  )
}
