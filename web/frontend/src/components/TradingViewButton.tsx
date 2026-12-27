import { ChartNoAxesCombined } from 'lucide-react'

import { cn } from '../lib/utils'

import { Button } from './ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from './ui/tooltip'
import type { tradingViewStockLink } from '../lib/trading-view'

interface TradingViewButtonProps {
  ticker: string
  link: ReturnType<typeof tradingViewStockLink>
  className?: string
}

export function TradingViewButton({ ticker, link, className }: TradingViewButtonProps) {
  if (!link) return null
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button asChild className={cn('size-11 text-muted-foreground', className)} size="icon-sm" variant="ghost">
          <a
            aria-label={`${ticker} の TradingView ${link.destination}を開く`}
            href={link.href}
            rel="noopener noreferrer"
            target="_blank"
          >
            <ChartNoAxesCombined aria-hidden="true" />
          </a>
        </Button>
      </TooltipTrigger>
      <TooltipContent>TradingView で{link.destination}を開く</TooltipContent>
    </Tooltip>
  )
}
