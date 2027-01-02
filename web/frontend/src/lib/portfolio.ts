export const TRADE_SIDE_LABELS = { buy: '買付', sell: '売却' } as const

export const REALIZED_PNL_BASIS = '古い買付から順に売却したものとして計算しています。税・手数料控除前で、証券口座の損益や税務上の損益とは異なる場合があります。'

export const ALLOCATION_LABELS: Readonly<Record<string, string>> = {
  holdings: '保有株式',
  available: '現金',
  reserved: '予約',
}

// Monetary gains use gold and losses use blue. Labels and signs carry the same meaning.
export function pnlTone(value: number | null): string {
  if (value === null || value === 0) return 'text-muted-foreground'
  return value > 0 ? 'text-profit' : 'text-loss'
}
