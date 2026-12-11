import { Pie, PieChart, ResponsiveContainer, Tooltip, type TooltipContentProps } from 'recharts'

import { formatYen } from '../lib/format'

const allocationLabels: Record<string, string> = {
  holdings: '保有株式',
  available: '現金',
  reserved: '予約',
}

export function AllocationTooltip({ active, payload }: Pick<TooltipContentProps, 'active' | 'payload'>) {
  if (!active || !payload?.length) return null
  const rows = payload.flatMap(({ type, name, value }) =>
    type !== 'none' && name && typeof value === 'number' && Number.isFinite(value)
      ? [{ name: String(name), value }]
      : [],
  )
  if (rows.length === 0) return null
  return (
    <div className="grid min-w-32 items-start gap-1.5 rounded-lg border border-border/50 bg-background px-2.5 py-1.5 text-xs shadow-xl">
      {rows.map(({ name, value }, index) => (
        <div className="flex w-full min-w-40 items-center justify-between gap-4" key={index}>
          <span className="text-muted-foreground">{allocationLabels[name] ?? name}</span>
          <span className="font-mono font-medium tabular-nums">{formatYen(value)}</span>
        </div>
      ))}
    </div>
  )
}

export default function AllocationChart({ allocation }: { allocation: { key: string; value: number; fill: string }[] }) {
  return (
    <div className="flex h-full w-full aspect-video justify-center text-xs [&_.recharts-layer]:outline-hidden [&_.recharts-sector]:outline-hidden [&_.recharts-surface]:outline-hidden">
      <ResponsiveContainer initialDimension={{ width: 320, height: 200 }}>
        <PieChart accessibilityLayer>
          <Tooltip content={AllocationTooltip} />
          <Pie data={allocation} dataKey="value" innerRadius={80} isAnimationActive={false} nameKey="key" outerRadius={100} paddingAngle={2} stroke="var(--chart-edge)" strokeLinejoin="round" strokeWidth={1} />
        </PieChart>
      </ResponsiveContainer>
    </div>
  )
}
