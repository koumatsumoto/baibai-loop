import { useId } from 'react'

import type { StrategyExperiment, StrategyRow } from '../api/strategy'
import { formatComparisonFraction, formatPct, formattedDecimalParts } from '../lib/format'
import { STRATEGY_GROUPS, strategyScatterData } from '../lib/strategy-presentation'

// A square, zero-centered common scale lets the two return axes be compared.
// Coordinates are presentation only; the engine owns every condition verdict.
const PLOT = { left: 53, top: 24, size: 254, width: 337, height: 324 } as const

function AxisRate({ value, x, y, anchor }: { value: number; x: number; y: number; anchor: 'middle' | 'end' }) {
  const text = formatPct(value * 100)
  const parts = formattedDecimalParts(text)
  return <text x={x} y={y} textAnchor={anchor} className="type-meta fill-muted-foreground">{parts ? <>{parts[1]}<tspan className="numeric-fraction">{parts[2]}</tspan>{parts[3]}</> : text}</text>
}

function Point({ row, x, y }: { row: StrategyRow; x: number; y: number }) {
  // Keep marker shapes different as well as colors. Missing rates never become a point.
  const title = `${row.company_name ?? row.ticker} (${row.ticker})：通常 ${formatComparisonFraction(row.usual_return!)}、景気悪化 ${formatComparisonFraction(row.recession_return!)}`
  return <g data-strategy-point={row.cohort}>
    <title>{title}</title>
    {row.cohort === 'both' ? <circle cx={x} cy={y} r={5} className="fill-chart-1 stroke-chart-edge" strokeWidth={1.4} />
      : row.cohort === 'baseline_only' ? <circle cx={x} cy={y} r={4.6} className="fill-surface stroke-chart-edge" strokeWidth={1.6} />
      : row.cohort === 'proposal_only' ? <path d={`M${x} ${y - 5}L${x + 5} ${y}L${x} ${y + 5}L${x - 5} ${y}Z`} className="fill-chart-3 stroke-chart-edge" strokeWidth={1.4} />
      : row.cohort === 'unknown' ? <circle cx={x} cy={y} r={4} className="fill-surface stroke-border-strong" strokeDasharray="2 2" strokeWidth={1.4} />
      : <rect x={x - 3} y={y - 3} width={6} height={6} rx={1} className="fill-muted-foreground" opacity={0.72} />}
  </g>
}

export function StrategyScatter({ experiment }: { experiment: StrategyExperiment }) {
  const { points, usualMinimum, recessionMinimum, limit, missing } = strategyScatterData(experiment)
  const id = useId()
  if (points.length === 0) return <p className="py-3 type-body text-muted-foreground" role="status">通常・景気悪化の両方を確認できる銘柄がありません。</p>
  const x = (value: number) => PLOT.left + PLOT.size * (value + limit) / (2 * limit)
  const y = (value: number) => PLOT.top + PLOT.size * (limit - value) / (2 * limit)
  const ticks = [-limit, -limit / 2, 0, limit / 2, limit]
  const bottom = PLOT.top + PLOT.size
  const right = PLOT.left + PLOT.size
  const rangeTop = recessionMinimum === null ? bottom : y(recessionMinimum)
  return <figure className="grid min-w-0 gap-2">
    <svg role="img" aria-labelledby={`${id}-title ${id}-desc`} viewBox={`0 0 ${PLOT.width} ${PLOT.height}`} className="mx-auto block h-auto w-full max-w-[26rem] overflow-visible" xmlns="http://www.w3.org/2000/svg">
      <title id={`${id}-title`}>通常想定と景気悪化想定の期末収益率</title>
      <desc id={`${id}-desc`}>{points.length}銘柄。横軸は通常、縦軸は景気悪化。色と形は条件適合の変化を示します。未確認の値は描画しません。</desc>
      <rect x={PLOT.left} y={PLOT.top} width={PLOT.size} height={PLOT.size} className="fill-surface stroke-border" />
      <rect x={x(usualMinimum)} y={PLOT.top} width={right - x(usualMinimum)} height={rangeTop - PLOT.top} className="fill-primary-soft" />
      {ticks.map(tick => <g key={tick} className="type-numeric">
        <line x1={x(tick)} y1={PLOT.top} x2={x(tick)} y2={bottom} className={tick === 0 ? 'stroke-border-strong' : 'stroke-border'} strokeWidth={tick === 0 ? 1.4 : 1} />
        <line x1={PLOT.left} y1={y(tick)} x2={right} y2={y(tick)} className={tick === 0 ? 'stroke-border-strong' : 'stroke-border'} strokeWidth={tick === 0 ? 1.4 : 1} />
        <AxisRate value={tick} x={x(tick)} y={bottom + 16} anchor="middle" />
        <AxisRate value={tick} x={PLOT.left - 7} y={y(tick) + 3.5} anchor="end" />
      </g>)}
      <line data-strategy-threshold="usual" x1={x(usualMinimum)} y1={PLOT.top} x2={x(usualMinimum)} y2={bottom} className="stroke-primary-ink" strokeDasharray="5 3" strokeWidth={1.4} />
      {recessionMinimum !== null && <line data-strategy-threshold="recession" x1={PLOT.left} y1={y(recessionMinimum)} x2={right} y2={y(recessionMinimum)} className="stroke-primary-ink" strokeDasharray="5 3" strokeWidth={1.4} />}
      <text x={PLOT.left} y={15} className="type-meta font-semibold fill-foreground">景気悪化想定</text>
      <text x={PLOT.left + PLOT.size / 2} y={PLOT.height - 8} textAnchor="middle" className="type-meta font-semibold fill-foreground">通常想定</text>
      {/* Draw neutral points first so selected/dropped examples remain visible at overlaps. */}
      {[...points].sort((a,b) => Number(a.row.cohort !== 'neither') - Number(b.row.cohort !== 'neither')).map(({ row, usual, recession }) => <Point key={row.assessment_id} row={row} x={x(usual)} y={y(recession)} />)}
    </svg>
    <figcaption className="grid gap-2 type-meta text-muted-foreground">
      <div className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1">
        {STRATEGY_GROUPS.filter(group => points.some(point => point.row.cohort === group.id)).map(group => <span key={group.id} className="inline-flex items-center gap-1.5"><span aria-hidden="true" className={`size-2.5 shrink-0 ${group.id === 'neither' ? 'rounded-sm' : group.id === 'proposal_only' ? 'rotate-45' : 'rounded-full'} border ${group.swatch}`} />{group.label}</span>)}
        <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-3 border border-dashed border-primary-ink bg-primary-soft" />変更案の適合範囲</span>
      </div>
      <p className="text-center">両想定を確認 {points.length}/{experiment.rows.length}件{missing > 0 && `（未確認 ${missing}件はグラフに含めない）`}</p>
    </figcaption>
  </figure>
}
