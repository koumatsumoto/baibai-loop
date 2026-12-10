import { useId } from 'react'

import { OPPORTUNITY_MODEL_LABELS } from '../api/opportunities'
import type { OpportunityItem } from '../api/types'

type Assessments = OpportunityItem['model_assessments']
type Assessment = NonNullable<Assessments>[number]

const STRENGTH = {
  [-2]: '−2 強い逆風',
  [-1]: '−1 逆風',
  0: '0 中立',
  1: '+1 追い風',
  2: '+2 強い追い風',
} as const
const CONFIDENCE = { low: { label: '低', level: 1 }, medium: { label: '中', level: 2 }, high: { label: '高', level: 3 } } as const

/** A fixed, shared scale: zero is the centre; a step is a quarter of the chart width. */
function StrengthBar({ strength }: { strength: Assessment['strength'] }) {
  const end = 50 + 25 * strength
  return (
    <svg aria-hidden="true" className="h-3 w-full" focusable="false" preserveAspectRatio="none" viewBox="0 0 100 12">
      <rect className="fill-muted" height="6" width="100" y="3" />
      {strength !== 0 && (
        <rect className={strength > 0 ? 'fill-positive' : 'fill-destructive'}
          height="6" width={Math.abs(end - 50)} x={Math.min(50, end)} y="3" />
      )}
      <line className={strength === 0 ? 'stroke-foreground' : 'stroke-border-strong'} strokeWidth={strength === 0 ? 3 : 1}
        vectorEffect="non-scaling-stroke" x1="50" x2="50" y1="0" y2="12" />
    </svg>
  )
}

export function OpportunityModelChart({ assessments }: { assessments: Assessments }) {
  const title = useId()
  return (
    <figure aria-labelledby={title} className="min-w-0 space-y-3">
      <figcaption>
        <h3 className="font-semibold" id={title}>割安評価を支える・弱める7モデル</h3>
        <p className="mt-1 text-sm text-muted-foreground">棒は、割安とみる判断を支えるか、弱めるかと、その度合いを示します。信頼度は根拠の確かさで、勝率ではありません。</p>
      </figcaption>
      <div aria-hidden="true" className="flex justify-between text-xs text-muted-foreground">
        <span>← 逆風</span><span>中立</span><span>追い風 →</span>
      </div>
      <ol aria-label="モデル別の評価" className="divide-y border-y">
        {Object.entries(OPPORTUNITY_MODEL_LABELS).map(([id, label]) => {
          const row = assessments?.find(entry => entry.model_id === id)
          return (
            <li className="grid min-w-0 gap-1.5 py-2.5" data-model-id={id} key={id}>
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 text-sm">
                <span className="font-semibold">{label}</span>
                {row ? (
                  <span className="flex flex-wrap gap-x-3">
                    <span className="font-medium tabular-nums">{STRENGTH[row.strength]}</span>
                    <span className="inline-flex items-center gap-1 text-muted-foreground">
                      信頼度：{CONFIDENCE[row.confidence].label}
                      <span aria-hidden="true" className="inline-flex gap-0.5">
                        {[1, 2, 3].map(level => (
                          <span className={level <= CONFIDENCE[row.confidence].level
                            ? 'size-1.5 rounded-sm bg-muted-foreground'
                            : 'size-1.5 rounded-sm border border-border-strong'} key={level} />
                        ))}
                      </span>
                    </span>
                  </span>
                ) : <span className="text-muted-foreground">未評価</span>}
              </div>
              {row && (
                <>
                  <StrengthBar strength={row.strength} />
                  <p className="text-sm leading-relaxed text-muted-foreground">{row.summary}</p>
                </>
              )}
            </li>
          )
        })}
      </ol>
    </figure>
  )
}
