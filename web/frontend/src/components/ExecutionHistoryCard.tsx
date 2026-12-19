import type { ReactNode } from 'react'

import type { ExecutionView } from '../api/types'
import { YenAmount } from './YenAmount'
import { Card } from './ui/card'

function groupExact(value: string): string {
  const [whole = '', fraction] = value.split('.')
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (fraction === undefined ? '' : `.${fraction}`)
}

function ExecutionMetric({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid min-w-0 grid-cols-[4.25rem_minmax(0,1fr)] content-start items-baseline gap-x-2 md:grid-cols-1">
      <dt className="text-muted-foreground md:text-right">{label}</dt>
      <dd className="min-w-0 text-right text-sm">{children}</dd>
    </div>
  )
}

function TradeDirectionIcon({ direction }: { direction: 'in' | 'out' }) {
  const arrow = direction === 'in' ? 'M3 12H16 M13 9L16 12L13 15' : 'M16 12H3 M6 9L3 12L6 15'
  return (
    <svg aria-hidden="true" className="size-4" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} viewBox="0 0 24 24">
      <path d="M11 9V6h10v12H11v-3" />
      <path d={arrow} />
    </svg>
  )
}

export function ExecutionHistoryCard({ executions }: { executions: ExecutionView[] }) {
  return (
    <Card className="gap-0 overflow-hidden py-0 shadow-sm">
      {executions.some(item => item.side === 'sell') && (
        <p className="border-b px-3 py-2 text-xs text-muted-foreground">売却損益は税・手数料前</p>
      )}
      {executions.length === 0 ? <p className="py-6 text-center text-sm text-muted-foreground">約定の記録はありません。</p> : (
        <ol className="divide-y">
          {executions.map((item, index) => {
            const buy = item.side === 'buy'
            return (
              <li className="grid min-w-0 gap-1.5 p-3 text-xs tabular-nums wrap-anywhere" key={`${item.occurred_on}:${item.ticker}:${index}`}>
                <dl className="grid min-w-0 gap-1.5 md:grid-cols-[minmax(0,1.6fr)_repeat(4,minmax(0,1fr))] md:gap-x-3">
                  <div>
                    <dt className="sr-only">銘柄</dt>
                    <dd className="flex min-w-0 items-center gap-2">
                      <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-surface-subtle text-primary-ink">
                        <TradeDirectionIcon direction={buy ? 'in' : 'out'} />
                      </span>
                      <div className="min-w-0">
                        <span className="block text-base leading-snug font-semibold text-foreground">{item.company_name || item.ticker}</span>
                        <span className="flex flex-wrap items-baseline gap-x-2 text-muted-foreground">
                          {item.company_name && <span className="font-mono">{item.ticker}</span>}
                          <span>{buy ? '買付' : '売却'}</span>
                        </span>
                      </div>
                    </dd>
                  </div>
                  <ExecutionMetric label="約定単価"><span className="font-medium">{groupExact(item.price_yen)}円／株</span></ExecutionMetric>
                  <ExecutionMetric label="数量">{item.quantity.toLocaleString('ja-JP')}株</ExecutionMetric>
                  <ExecutionMetric label="損益">
                    {buy ? (
                      <span className="text-xs text-muted-foreground">対象外</span>
                    ) : item.gross_pnl_yen === null ? (
                      <span className="text-xs text-muted-foreground">未確定</span>
                    ) : (
                      <YenAmount tone="pnl" value={item.gross_pnl_yen} />
                    )}
                  </ExecutionMetric>
                  <ExecutionMetric label="約定日"><time className="text-xs" dateTime={item.occurred_on}>{item.occurred_on}</time></ExecutionMetric>
                </dl>
                {item.purchase_lots.length > 0 && (
                  <div className="grid gap-1 border-l-2 pl-3 text-xs text-muted-foreground">
                    <p>対応する買付（台帳）</p>
                    <ul className="grid gap-1 tabular-nums">
                      {item.purchase_lots.map((lot, lotIndex) => (
                        <li className="flex flex-wrap items-baseline gap-x-3 gap-y-1" key={`${lot.occurred_on}:${lotIndex}`}>
                          <time dateTime={lot.occurred_on}>{lot.occurred_on}</time>
                          <span>{lot.converted ? '売却時換算 ' : ''}{lot.quantity.split('/').map(groupExact).join('/')}株</span>
                          <span>{lot.converted ? '買付時 ' : ''}{groupExact(lot.price_yen)}円／株</span>
                          {lot.converted && <span>取得額 <YenAmount value={lot.cost_yen} /></span>}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </li>
            )
          })}
        </ol>
      )}
    </Card>
  )
}
