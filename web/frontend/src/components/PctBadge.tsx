import { cn } from '../lib/utils'
import { EMPTY, formatHoldingPnlPct, formatPct } from '../lib/format'
import { pnlTone } from '../lib/portfolio'
import { NumericText } from './NumericText'

interface PctBadgeProps {
  value: number | null
  tone?: 'plain' | 'pnl'
  className?: string
}

export function PctBadge({ value, tone = 'plain', className }: PctBadgeProps) {
  if (value === null) return <span className={cn('text-muted-foreground', className)}>{EMPTY}</span>
  return (
    <NumericText
      className={cn('font-medium', tone === 'pnl' && pnlTone(value), className)}
      text={tone === 'pnl' ? formatHoldingPnlPct(value) : formatPct(value, { sign: true })}
    />
  )
}
