import { Link } from 'react-router'
import type { HoldingView } from '../api/types'
import { SectorIcon } from './SectorIcon'

export function PortfolioSecurityIdentity({ security }: { security: Pick<HoldingView, 'ticker' | 'company_name' | 'sector'> }) {
  return (
    <div className="flex items-center gap-0.5">
      <SectorIcon ticker={security.ticker} sector={security.sector} />
      {/* The ledger currently contains JP securities. The report list resolves
          the exact code only after the user opens it, including no-report cases. */}
      <Link
        aria-label={`${security.ticker} の調査レポートを探す`}
        className="flex min-h-11 min-w-0 flex-col justify-center rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        to={`/opportunities/jp?${new URLSearchParams({ ticker: security.ticker })}`}
      >
        <span className="type-numeric font-semibold text-foreground underline decoration-muted-foreground underline-offset-2">{security.ticker}</span>
        {security.company_name && (
          <span className="mt-0.5 line-clamp-2 w-[7em] whitespace-normal type-meta text-muted-foreground wrap-anywhere sm:w-[9em]">{security.company_name}</span>
        )}
      </Link>
    </div>
  )
}
