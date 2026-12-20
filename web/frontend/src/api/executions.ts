import { isCalendarDay } from '../lib/format'
import type { ExecutionView, PurchaseLotView } from './types'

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

// An older dashboard can omit history; do not treat that as a confirmed empty list.
export function parseExecutions(value: unknown): ExecutionView[] | null | undefined {
  if (value === undefined) return undefined
  return Array.isArray(value) && value.every(execution) ? value : null
}
