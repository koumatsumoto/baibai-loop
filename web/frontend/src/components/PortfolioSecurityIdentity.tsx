import type { ReactNode } from 'react'
import { Link } from 'react-router'
import type { HoldingView } from '../api/types'
import { cn } from '../lib/utils'
import { SectorIcon } from './SectorIcon'

// Ledger entries are JP securities. Opening research resolves the exact code,
// including cases with no report, without reading the report list in advance.
export function PortfolioResearchLink({ ticker, children, className }: { ticker: string; children: ReactNode; className?: string }) {
  return (
    <Link
      aria-label={`${ticker} の調査レポートを探す`}
      className={cn('flex min-h-11 min-w-0 flex-col justify-center rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring', className)}
      to={`/opportunities/jp?${new URLSearchParams({ ticker })}`}
    >
      {children}
    </Link>
  )
}

export function PortfolioSecurityIdentity({ security }: { security: Pick<HoldingView, 'ticker' | 'company_name' | 'sector'> }) {
  return (
    <div className="flex items-center gap-0.5">
      <SectorIcon ticker={security.ticker} sector={security.sector} />
      <PortfolioResearchLink ticker={security.ticker}>
        <span className="type-numeric font-semibold text-foreground underline decoration-muted-foreground underline-offset-2">{security.ticker}</span>
        {security.company_name && (
          <span className="mt-0.5 line-clamp-2 w-[7em] whitespace-normal type-meta text-muted-foreground wrap-anywhere sm:w-[9em]">{security.company_name}</span>
        )}
      </PortfolioResearchLink>
    </div>
  )
}
