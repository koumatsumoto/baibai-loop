import type { HoldingView } from '../api/types'
import { SectorIcon } from './SectorIcon'

export function PortfolioSecurityIdentity({ security }: { security: Pick<HoldingView, 'ticker' | 'company_name' | 'sector'> }) {
  return (
    <div className="flex items-center gap-0.5">
      <SectorIcon ticker={security.ticker} sector={security.sector} />
      <div>
        <span className="type-numeric font-semibold text-foreground">{security.ticker}</span>
        {security.company_name && (
          <span className="mt-0.5 line-clamp-2 w-[7em] whitespace-normal type-meta text-muted-foreground wrap-anywhere sm:w-[9em]">{security.company_name}</span>
        )}
      </div>
    </div>
  )
}
