import { Pie, PieChart, Tooltip, type TooltipContentProps } from 'recharts'

import { formatYen } from '../lib/format'
import { NumericText } from './NumericText'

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
    <div className="grid min-w-32 items-start gap-1.5 rounded-lg border border-border/50 bg-background px-2.5 py-1.5 type-meta shadow-xl">
      {rows.map(({ name, value }, index) => (
        <div className="flex w-full min-w-40 items-center justify-between gap-4" key={index}>
          <span className="text-muted-foreground">{allocationLabels[name] ?? name}</span>
          <NumericText className="font-medium" text={formatYen(value)} />
        </div>
      ))}
    </div>
  )
}

export default function AllocationChart({ allocation }: { allocation: { key: string; value: number; fill: string }[] }) {
  return (
    <div className="absolute inset-0 grid place-items-center text-xs">
      <PieChart accessibilityLayer aria-label="資産配分" width={220} height={220}>
        <Tooltip content={AllocationTooltip} wrapperStyle={{ zIndex: 1 }} />
        <Pie
          data={allocation} dataKey="value" nameKey="key" rootTabIndex={-1}
          startAngle={90} endAngle={-270} innerRadius={74} outerRadius={100}
          stroke="var(--chart-edge)" strokeLinejoin="round" strokeWidth={1}
          isAnimationActive={false}
        />
      </PieChart>
    </div>
  )
}
