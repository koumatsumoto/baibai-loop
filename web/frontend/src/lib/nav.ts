import { matchPath } from 'react-router'

// Run history and step logs stay on GitHub; the serving Worker does not fetch them.
export const ACTIONS_URL =
  'https://github.com/koumatsumoto/baibai-loop/actions/workflows/cloud-daily-batch-current.yml'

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
