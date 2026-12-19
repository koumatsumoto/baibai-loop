import type { ExecutionView } from '../api/types'
import { YenAmount } from './YenAmount'
import { Card } from './ui/card'

function groupExact(value: string): string {
  const [whole = '', fraction] = value.split('.')
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (fraction === undefined ? '' : `.${fraction}`)
}

export function ExecutionHistoryCard({ executions }: { executions: ExecutionView[] }) {
  return (
    <Card className="gap-0 overflow-hidden py-0 shadow-sm">
      {executions.length === 0 ? <p className="py-6 text-center text-sm text-muted-foreground">約定の記録はありません。</p> : (
        <ol className="divide-y">
          {executions.map((item, index) => (
            <li className="grid min-w-0 gap-2 px-5 py-3 text-sm sm:px-6" key={`${item.occurred_on}:${item.ticker}:${index}`}>
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                <p className="min-w-0 font-semibold wrap-anywhere">
                  {item.company_name || item.ticker}
                  {item.company_name && <span className="ml-2 font-mono text-xs font-normal text-muted-foreground">{item.ticker}</span>}
                </p>
                <time className="shrink-0 text-xs tabular-nums text-muted-foreground" dateTime={item.occurred_on}>{item.occurred_on}</time>
              </div>
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 tabular-nums">
                <span>{item.side === 'buy' ? '買付' : '売却'} {item.quantity.toLocaleString('ja-JP')}株 × {groupExact(item.price_yen)}円</span>
                {item.gross_pnl_yen !== null && <span>売却損益（税・手数料前） <YenAmount tone="pnl" value={item.gross_pnl_yen} /></span>}
              </div>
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
          ))}
        </ol>
      )}
    </Card>
  )
}
