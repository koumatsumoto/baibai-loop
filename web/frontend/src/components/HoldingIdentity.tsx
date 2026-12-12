import type { HoldingView } from '../api/types'
import { SectorIcon } from './SectorIcon'

export function HoldingIdentity({ holding }: { holding: Pick<HoldingView, 'ticker' | 'company_name' | 'sector'> }) {
  return (
    <div className="flex items-center gap-0.5">
      <SectorIcon ticker={holding.ticker} sector={holding.sector} />
      <div>
        <span className="font-mono font-semibold text-foreground tabular-nums">{holding.ticker}</span>
        {holding.company_name && (
          <span className="mt-0.5 line-clamp-2 w-[7em] whitespace-normal text-xs text-muted-foreground wrap-anywhere sm:w-[9em]">{holding.company_name}</span>
        )}
      </div>
    </div>
  )
}
