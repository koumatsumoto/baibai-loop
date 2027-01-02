import { matchPath, type Location, type NavigationType } from 'react-router'

// Run history and step logs stay on GitHub; the serving Worker does not fetch them.
export const ACTIONS_URL =
  'https://github.com/koumatsumoto/baibai-loop/actions/workflows/cloud-daily-batch-current.yml'

const PORTFOLIO_PATH = '/portfolio'
export const WORLD_PATH = '/world'
export const STRATEGY_PATH = '/strategy'
export const ETF_PATH = '/opportunities/etf'
export const ETF_COUNTRIES = { IN: 'インド', ID: 'インドネシア' } as const
export type EtfCountry = keyof typeof ETF_COUNTRIES

export function etfCountry(value: string | null | undefined): EtfCountry | undefined {
  return value === 'IN' || value === 'ID' ? value : undefined
}

export function etfResearchHref(country?: EtfCountry) {
  return country ? ETF_PATH + '?country=' + country : ETF_PATH
}

export function strategyAreaHref(area: string) {
  const country = etfCountry(area)
  return country ? STRATEGY_PATH + '?area=' + country : STRATEGY_PATH
}
export const EXECUTION_HISTORY_PATH = `${PORTFOLIO_PATH}/executions`
export const REPORT_WIDE_VIEW = '(min-width: 48rem)'

export function startsMarketListAtTop(location: Partial<Pick<Location, 'state'>>, navigation: NavigationType) {
  return navigation !== 'POP' && location.state?.marketListTop === true
}

// History restoration, report selection and fragment links each own their scroll position.
export function shouldStartAtTop(previousPath: string, next: Pick<Location, 'pathname' | 'hash'> & Partial<Pick<Location, 'state'>>, navigation: NavigationType) {
  return !next.hash && (startsMarketListAtTop(next, navigation)
    || (navigation !== 'POP' && next.state?.pageTop === true)
    || (navigation === 'PUSH' && previousPath !== next.pathname))
}

export function reportFocusTarget(panel: HTMLElement, hash: string, navigation: NavigationType, sameSelection: boolean) {
  // Returning from the list must not override an explicit link within the report.
  if (hash === '#countercase' || hash === '#sources') return panel.querySelector<HTMLElement>(hash)
  // A candidate can be reselected while its report is off screen.
  if (sameSelection && (hash || navigation === 'POP')) return null
  if (window.matchMedia(REPORT_WIDE_VIEW).matches
    && panel.getBoundingClientRect().top >= parseFloat(getComputedStyle(panel).scrollMarginTop)) return null
  return panel
}

interface NavTab {
  readonly to: string
  readonly label: string
  readonly activeHref: (pathname: string) => string | undefined
}

export const NAV_TABS = {
  portfolio: {
    to: PORTFOLIO_PATH, label: '資産', activeHref: (pathname) =>
      pathname === '/' || matchPath(PORTFOLIO_PATH, pathname) || matchPath(EXECUTION_HISTORY_PATH, pathname)
        ? PORTFOLIO_PATH : undefined,
  },
  world: {
    to: WORLD_PATH, label: '世界', activeHref: (pathname) =>
      matchPath(WORLD_PATH, pathname) ? WORLD_PATH : undefined,
  },
  strategy: {
    to: STRATEGY_PATH, label: '戦略', activeHref: (pathname) =>
      matchPath(STRATEGY_PATH, pathname) ? STRATEGY_PATH : undefined,
  },
  opportunities: {
    to: '/opportunities/jp', label: '調査', activeHref: (pathname) =>
      matchPath('/opportunities/jp', pathname) ? '/opportunities/jp'
        : matchPath('/opportunities/us', pathname) ? '/opportunities/us'
          : matchPath(ETF_PATH, pathname) ? ETF_PATH : undefined,
  },
} as const satisfies Record<'portfolio' | 'world' | 'opportunities' | 'strategy', NavTab>
