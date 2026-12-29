import { formattedDecimalParts } from '../lib/format'
import { cn } from '../lib/utils'

function NumericContent({ text, fractionTag: FractionTag }: { text: string; fractionTag: 'span' | 'tspan' }) {
  const decimal = formattedDecimalParts(text)
  return decimal ? <>{decimal[1]}<FractionTag className="numeric-fraction">{decimal[2]}</FractionTag>{decimal[3]}</> : text
}

export function NumericText({ text, className }: { text: string; className?: string }) {
  return (
    <span className={cn('type-numeric', className)}>
      <NumericContent text={text} fractionTag="span" />
    </span>
  )
}

/** Numeric content for an existing SVG text element, using the same fractional role as HTML. */
export function SvgNumericContent({ text }: { text: string }) {
  return <NumericContent text={text} fractionTag="tspan" />
}
