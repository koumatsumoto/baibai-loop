import { formattedDecimalParts } from '../lib/format'
import { cn } from '../lib/utils'

export function NumericText({ text, className }: { text: string; className?: string }) {
  const decimal = formattedDecimalParts(text)
  return (
    <span className={cn('type-numeric', className)}>
      {decimal ? <>{decimal[1]}<span className="numeric-fraction">{decimal[2]}</span>{decimal[3]}</> : text}
    </span>
  )
}
