import { cn } from '../lib/utils'

// Only a single, already formatted numeric value qualifies, not report prose or a range.
const formattedDecimal = /^((?:約)?[-+−]?[￥¥$]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.)([0-9]+)((?: (?:JPY|USD)|円|[%％])?(?:(?:超|未満)(?:の(?:利益|損失))?)?)$/

export function NumericText({ text, className }: { text: string; className?: string }) {
  const decimal = formattedDecimal.exec(text)
  return (
    <span className={cn('type-numeric', className)}>
      {decimal ? <>{decimal[1]}<span className="numeric-fraction">{decimal[2]}</span>{decimal[3]}</> : text}
    </span>
  )
}
