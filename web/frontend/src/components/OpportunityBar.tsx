// Both scales share a midpoint, but model direction and monetary gains use different colors.
export function OpportunityBar({ fraction, kind }: { fraction: number; kind: 'strength' | 'return' }) {
  const end = 50 + 50 * fraction
  const fill = kind === 'strength'
    ? (fraction > 0 ? 'fill-positive' : 'fill-destructive')
    : (fraction > 0 ? 'fill-profit' : 'fill-loss')
  return (
    <svg aria-hidden="true" className="h-3 w-full" focusable="false" preserveAspectRatio="none" viewBox="0 0 100 12">
      <rect className="fill-muted" height="6" width="100" y="3" />
      {fraction !== 0 && (
        <rect className={fill}
          height="6" width={Math.abs(end - 50)} x={Math.min(50, end)} y="3" />
      )}
      <line className={fraction === 0 ? 'stroke-foreground' : 'stroke-border-strong'} strokeWidth={fraction === 0 ? 3 : 1}
        vectorEffect="non-scaling-stroke" x1="50" x2="50" y1="0" y2="12" />
    </svg>
  )
}
