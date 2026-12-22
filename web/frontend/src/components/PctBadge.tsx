import { EMPTY, formatHoldingPnlPct } from '../lib/format'
import { pnlTone } from '../lib/portfolio'
import { NumericText } from './NumericText'

export function PctBadge({ value }: { value: number | null }) {
  if (value === null) return <span className="text-muted-foreground">{EMPTY}</span>

  return (
    <NumericText className={`font-medium ${pnlTone(value)}`} text={formatHoldingPnlPct(value)} />
  )
}
