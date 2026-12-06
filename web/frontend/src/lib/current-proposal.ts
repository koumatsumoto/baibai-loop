export function currentProposalHref(path: string, proposal: string, ticker: string): string {
  return `${path}?${new URLSearchParams({ proposal, ticker })}`
}

export function currentProposalSelection(search: URLSearchParams) {
  const proposalId = search.get('proposal')
  const ticker = search.get('ticker')
  if (proposalId === null && ticker === null) return null
  if (!proposalId || !ticker || search.getAll('proposal').length !== 1 || search.getAll('ticker').length !== 1) return false
  return { proposalId, ticker }
}
