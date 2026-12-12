// 両図のゼロは同じ位置。強さは5段階、損益は連続量なので、段階の目盛りは強さだけに付ける。
export function OpportunityBar({ fraction, kind }: { fraction: number; kind: 'strength' | 'return' }) {
  const end = 50 + 50 * fraction
  const fill = kind === 'strength'
    ? (fraction > 0 ? 'fill-positive' : 'fill-destructive')
    : (fraction > 0 ? 'fill-profit' : 'fill-loss')
  return (
    <svg aria-hidden="true" className="h-3 w-full" focusable="false" preserveAspectRatio="none" viewBox="0 0 100 12">
      <rect className="fill-border" height="2" width="100" y="5" />
      {kind === 'strength' && (
        <path className="stroke-border-strong" d="M25 3v6 M75 3v6" vectorEffect="non-scaling-stroke" />
      )}
      {fraction !== 0 && (
        <rect className={fill}
          height="6" width={Math.abs(end - 50)} x={Math.min(50, end)} y="3" />
      )}
      <line className="stroke-foreground" strokeWidth={fraction === 0 ? 3 : 1}
        vectorEffect="non-scaling-stroke" x1="50" x2="50" y1="0" y2="12" />
    </svg>
  )
}
