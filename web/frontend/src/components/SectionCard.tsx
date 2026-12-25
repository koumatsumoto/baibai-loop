import type { ReactNode } from 'react'

import { cn } from '../lib/utils'
import { InfoHint } from './InfoHint'
import { Card, CardDescription, CardHeader, CardTitle } from './ui/card'

interface SectionCardProps {
  /** Also names the ⓘ for assistive technology, so it stays a plain string. */
  title: string
  leading?: ReactNode
  hint?: ReactNode
  hintLabel?: string
  description?: ReactNode
  meta?: ReactNode
  action?: ReactNode
  padded?: boolean
  children: ReactNode
}

export function SectionCard({ title, leading, hint, hintLabel = title, description, meta, action, padded = false, children }: SectionCardProps) {
  return (
    <Card className="gap-0 overflow-hidden py-0 shadow-sm">
      {/* Match the primitive's border-specific bottom padding. */}
      <CardHeader className="flex flex-row items-start gap-2 border-b px-5 pt-(--card-spacing) sm:px-6">
        <div className={cn('flex min-w-0 flex-1 flex-wrap justify-between gap-x-4 gap-y-2', hint === undefined && action === undefined ? 'items-start' : 'min-h-11 items-center')}>
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              {leading}
              <CardTitle aria-level={2} className="wrap-anywhere" role="heading">{title}</CardTitle>
            </div>
            {description !== undefined && <CardDescription className="mt-1">{description}</CardDescription>}
          </div>
          {meta}
        </div>
        {action}
        {hint !== undefined && <InfoHint label={hintLabel}>{hint}</InfoHint>}
      </CardHeader>
      {padded ? <div className="px-5 py-4 sm:px-6">{children}</div> : children}
    </Card>
  )
}
