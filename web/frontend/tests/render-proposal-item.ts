import { createElement, type ComponentProps } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import { ProposalItemCard } from '../src/pages/ProposalPage'

export function renderProposalItem(item: ComponentProps<typeof ProposalItemCard>['item'], openedAt?: string) {
  return renderToStaticMarkup(createElement(ProposalItemCard, { item, openedAt }))
}
