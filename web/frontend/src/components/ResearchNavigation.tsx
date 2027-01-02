import type { Ref } from 'react'
import { Link, useLinkClickHandler } from 'react-router'

import { OPPORTUNITY_MARKETS, type OpportunityMarket } from '../api/opportunities'
import { ETF_PATH } from '../lib/nav'

type ResearchMarket = OpportunityMarket | 'etf'
const choices = ['jp', 'us', 'etf'] as const

function ResearchLink({ market, current, activeLink }: {
  market: ResearchMarket, current: boolean, activeLink: Ref<HTMLAnchorElement>,
}) {
  const to = market === 'etf' ? ETF_PATH : `/opportunities/${market}`
  const keyboardClick = useLinkClickHandler(to, { state: { focusMarket: market } })
  return <Link aria-current={current ? 'page' : undefined}
    className="route-choice flex min-h-11 items-center justify-center px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring"
    onClick={current ? undefined : event => {
      if (!event.defaultPrevented && event.detail === 0) keyboardClick(event)
    }}
    ref={current ? activeLink : undefined} to={to}>
    {market === 'etf' ? 'ETF' : OPPORTUNITY_MARKETS[market].label}
  </Link>
}

export function ResearchNavigation({ current, activeLink }: { current: ResearchMarket, activeLink: Ref<HTMLAnchorElement> }) {
  return <nav aria-label="調査対象" className="grid w-full max-w-80 grid-cols-3 gap-1">
    {choices.map(market => <ResearchLink market={market} current={current === market} activeLink={activeLink} key={market} />)}
  </nav>
}
