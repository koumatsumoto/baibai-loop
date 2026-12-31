import { useId } from 'react'

import { OPPORTUNITY_MODEL_LABELS } from '../api/opportunities'
import type { OpportunityItem } from '../api/types'
import { InfoHint } from './InfoHint'
import { OpportunityBar } from './OpportunityBar'
import { CardDisclosureSummary } from './ui/card'

type Assessments = OpportunityItem['model_assessments']

const STRENGTH = {
  [-2]: '−2 強い逆風',
  [-1]: '−1 逆風',
  0: '0 中立',
  1: '+1 追い風',
  2: '+2 強い追い風',
} as const
const CONFIDENCE = { low: '低', medium: '中', high: '高' } as const

export function OpportunityModelChart({ assessments }: { assessments: Assessments }) {
  const title = useId()
  if (!assessments?.length) return <h3 className="type-body text-muted-foreground">7モデルの評価は未収録です。</h3>
  const rows = Object.entries(OPPORTUNITY_MODEL_LABELS).map(([id, label]) => ({
    id, label, assessment: assessments.find(entry => entry.model_id === id),
  }))
  return (
    <figure aria-labelledby={title} className="min-w-0 space-y-2">
      <figcaption>
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-baseline gap-x-1.5">
            <h3 className="type-heading" id={title}>7モデルの評価</h3>
            <span className="type-meta type-numeric text-muted-foreground">収録 {assessments.length}/7</span>
          </div>
          <InfoHint label="モデルの強さと信頼度">
            追い風は割安の仮説を支える材料、逆風はそれを弱める材料です。信頼度は根拠の確かさで、勝率ではありません。
            収録数はレポートに記載された評価観点の数で、データの充足やモデルの生成状況を示すものではありません。
            {assessments.length < 7 && ' 未収録は評価が掲載されていない状態で、中立や未調査を意味しません。'}
          </InfoHint>
        </div>
      </figcaption>
      <ol aria-label="モデル別の評価" className="divide-y border-y" role="list">
        {rows.map(({ id, label, assessment: row }) => (
          <li className="grid min-w-0 gap-1 py-2.5 type-body" data-model-id={id} key={id}>
            <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
              <h4 className="font-semibold">{label}</h4>
              {row ? (
                <span className="flex flex-wrap items-baseline gap-x-3">
                  <span className="font-medium type-numeric">{STRENGTH[row.strength]}</span>
                  <span className="type-meta text-muted-foreground">信頼度：{CONFIDENCE[row.confidence]}</span>
                </span>
              ) : <span className="text-muted-foreground">未収録</span>}
            </div>
            {row && <OpportunityBar fraction={row.strength / 2} kind="strength" />}
          </li>
        ))}
      </ol>
      <details className="type-body">
        <CardDisclosureSummary>モデル別の根拠</CardDisclosureSummary>
        <dl className="grid gap-3">
          {rows.map(({ id, label, assessment: row }) => row && (
            <div className="grid gap-1" data-model-reason={id} key={id}>
              <dt className="font-semibold">{label}</dt>
              <dd className="leading-relaxed text-muted-foreground">{row.summary}</dd>
            </div>
          ))}
        </dl>
      </details>
    </figure>
  )
}
