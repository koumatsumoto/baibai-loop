import { ChartNoAxesCombined } from 'lucide-react'

import { Button } from './ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from './ui/tooltip'
import { tradingViewStockLink } from '../lib/trading-view'

interface TradingViewButtonProps {
  ticker: string
}

export function TradingViewButton({ ticker }: TradingViewButtonProps) {
  const link = tradingViewStockLink({ market: 'JP', ticker })
  if (!link) return null
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button asChild size="icon-sm" variant="ghost">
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
