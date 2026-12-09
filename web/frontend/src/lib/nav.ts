import { matchPath } from 'react-router'

// Run history and step logs stay on GitHub; the serving Worker does not fetch them.
export const ACTIONS_URL =
  'https://github.com/koumatsumoto/baibai-loop/actions/workflows/cloud-daily-batch-current.yml'

export const PROPOSAL_MARKETS = {
  japan: { to: '/proposal', label: '日本株' },
  us: { to: '/us-proposal', label: '米国株' },
} as const

export function proposalMarketForPath(pathname: string) {
  return Object.values(PROPOSAL_MARKETS).find(({ to }) => matchPath(to, pathname) !== null)
}

// Saved proposals are read-only reports, not an authoring or order entry screen.
interface NavTab {
  readonly to: string
  readonly label: string
  readonly activeHref: (pathname: string) => string | undefined
}

export const NAV_TABS: readonly NavTab[] = [
  {
    to: '/opportunities/jp', label: '割安評価', activeHref: (pathname) =>
      pathname === '/' || matchPath('/opportunities/jp', pathname) ? '/opportunities/jp'
        : matchPath('/opportunities/us', pathname) ? '/opportunities/us' : undefined,
  },
  { to: '/portfolio', label: '資産状況', activeHref: (pathname) => matchPath('/portfolio', pathname) ? '/portfolio' : undefined },
]
