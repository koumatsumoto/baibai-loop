import type { StrategyExperiment, StrategyRow } from '../api/strategy'
import type { ResearchLane } from '../api/types'

export const RESEARCH_LANE_LABELS = {
  alternative_financial_research: '財務の別の根拠から調査',
  conditional_event_research: '企業再編などを調査',
  growth_research: '成長を調査',
  input_review: '資料を確認',
  no_current_hypothesis: '主な発掘経路なし',
} as const satisfies Record<ResearchLane, string>

// These are condition-comparison outcomes, not monetary profit/loss colors.
export const STRATEGY_GROUPS = [
  { id: 'both', label: '変更後も適合', swatch: 'bg-chart-1 border-chart-edge' },
  { id: 'baseline_only', label: '変更で外れた', swatch: 'bg-surface border-chart-edge' },
  { id: 'proposal_only', label: '変更で追加', swatch: 'bg-chart-3 border-chart-edge' },
  { id: 'unknown', label: '比較不能', swatch: 'bg-surface border-border-strong border-dashed' },
  { id: 'neither', label: '両方で非適合', swatch: 'bg-muted-foreground border-muted-foreground' },
] as const satisfies ReadonlyArray<{ id: StrategyRow['cohort']; label: string; swatch: string }>

export function strategyReportHref(item: Pick<StrategyRow, 'ticker' | 'assessment_id'>, market: StrategyExperiment['source']['market']) {
  return `/opportunities/${market.toLowerCase()}?${new URLSearchParams({ ticker: item.ticker, assessment: item.assessment_id })}`
}

// Shared geometry data for the display; condition classification stays in the engine.
export function strategyScatterData(experiment: StrategyExperiment) {
  const missingRows: StrategyRow[] = []
  const points = experiment.rows.flatMap(row => {
    if (row.usual_return === null || row.recession_return === null) {
      missingRows.push(row)
      return []
    }
    return [{ row, usual: Number(row.usual_return), recession: Number(row.recession_return) }]
  })
  const usualMinimum = Number(experiment.proposal.usual_minimum_return)
  const recessionMinimum = experiment.proposal.recession_minimum_return === null ? null : Number(experiment.proposal.recession_minimum_return)
  const magnitude = Math.max(0.1, Math.abs(usualMinimum), Math.abs(recessionMinimum ?? 0),
    ...points.flatMap(point => [Math.abs(point.usual), Math.abs(point.recession)])) * 1.08
  const power = 10 ** Math.floor(Math.log10(magnitude / 4))
  const step = ([1, 2, 5, 10].find(factor => factor * power >= magnitude / 4) ?? 10) * power
  const limit = Math.ceil(magnitude / step) * step
  return { points, usualMinimum, recessionMinimum, limit, missingRows }
}
