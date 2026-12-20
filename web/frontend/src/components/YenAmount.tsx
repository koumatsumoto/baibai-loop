import { cn } from '../lib/utils'
import { EMPTY, formatYen } from '../lib/format'
import { pnlTone } from '../lib/portfolio'
import { NumericText } from './NumericText'

interface YenAmountProps {
  value: number | null
  tone?: 'plain' | 'pnl'
  className?: string
}

export function YenAmount({ value, tone = 'plain', className }: YenAmountProps) {
  if (value === null) return <span className={cn('text-muted-foreground', className)}>{EMPTY}</span>
  const pnl = tone === 'pnl'
  const prefix = pnl && value > 0 ? '+' : ''
  return (
    <NumericText className={cn(pnl && pnlTone(value), className)} text={prefix + formatYen(value)} />
  )
}
