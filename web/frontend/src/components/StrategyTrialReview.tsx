import type { TrialReview } from '../api/types'

export function TrialDecision({ review, comparisonFact }: { review: TrialReview; comparisonFact?: string }) {
  return <div className="grid min-w-0 gap-1 border-l-2 border-primary-action pl-3">
    <p className="type-meta text-muted-foreground">今回の判断</p>
    <p className="type-body font-semibold report-prose">{review.conclusion}</p>
    <p className="type-body report-prose">{review.reason}</p>
    {comparisonFact && <p className="type-body report-prose">{comparisonFact}</p>}
  </div>
}

export function TrialNextAction({ review }: { review: TrialReview }) {
  return <div className="grid min-w-0 gap-1 border-t pt-3">
    <h3 className="type-body font-medium">次に確かめること</h3>
    <p className="type-body report-prose">{review.next_action}</p>
  </div>
}
