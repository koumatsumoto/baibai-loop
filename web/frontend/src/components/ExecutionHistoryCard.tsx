import type { ExecutionView, PurchaseLotView } from '../api/types'
import { isCalendarDay } from '../lib/format'
import { SectionCard } from './SectionCard'
import { YenAmount } from './YenAmount'

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function integer(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value)
}

function positiveDecimal(value: unknown): value is string {
  return typeof value === 'string' && /^\d+(?:\.\d+)?$/.test(value) && /[1-9]/.test(value)
}

function lotQuantity(value: unknown): boolean {
  return positiveDecimal(value) || (typeof value === 'string' && /^[1-9]\d*\/[1-9]\d*$/.test(value))
}

function purchaseLot(value: unknown): value is PurchaseLotView {
  return record(value) && isCalendarDay(value.occurred_on) && positiveDecimal(value.price_yen)
    && lotQuantity(value.quantity) && integer(value.cost_yen) && value.cost_yen >= 0
    && typeof value.converted === 'boolean'
}

function execution(value: unknown): value is ExecutionView {
  if (!record(value) || typeof value.ticker !== 'string' || !value.ticker.trim()
    || (value.company_name !== null && typeof value.company_name !== 'string')
    || !isCalendarDay(value.occurred_on) || !integer(value.quantity) || value.quantity <= 0
    || !positiveDecimal(value.price_yen) || !Array.isArray(value.purchase_lots)
    || !value.purchase_lots.every(purchaseLot)) return false
  const hasLots = value.purchase_lots.length > 0
  if (value.side === 'buy') return !hasLots && value.gross_pnl_yen === null
  return value.side === 'sell' && (hasLots ? integer(value.gross_pnl_yen) : value.gross_pnl_yen === null)
}

function groupExact(value: string): string {
  const [whole = '', fraction] = value.split('.')
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (fraction === undefined ? '' : `.${fraction}`)
}

export function ExecutionHistoryCard({ value }: { value: unknown }) {
  // A previously published dashboard has no history. Keep its other sections usable.
  if (value === undefined) return null
  if (!Array.isArray(value) || !value.every(execution)) {
    return <SectionCard title="約定履歴"><p className="text-sm text-muted-foreground" role="alert">約定履歴を読み込めません。</p></SectionCard>
  }

  return (
    <SectionCard title="約定履歴">
      {value.length === 0 ? <p className="py-6 text-center text-sm text-muted-foreground">約定の記録はありません。</p> : (
        <ol className="divide-y">
          {value.map((item, index) => (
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
    </SectionCard>
  )
}
