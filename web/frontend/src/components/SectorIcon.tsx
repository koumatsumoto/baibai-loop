import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'

// 小さく並べても東証33業種を見分けられるよう、色ではなく輪郭で区別する。
const sectorPaths = new Map([
  ['水産・農林業', 'M12 15v-3C12 6 16 4 21 4c0 6-3 8-9 8C12 8 9 6 3 6c0 5 3 7 9 7M3 20q4-3 9-1t9-1'],
  ['鉱業', 'M2 19 10 5l5 8 3-4 4 10ZM7 11l3 2 3-3'],
  ['建設業', 'M4 16c0-5 2-9 6-10l.5 5M20 16c0-5-2-9-6-10l-.5 5M10 6V4h4v2M2.5 16h19v3h-19Z'],
  ['食料品', 'M3 12h18c-.5 5-4 8-9 8s-8.5-3-9-8ZM9 21h6M5 7l15-5M8 8h13'],
  ['繊維製品', 'M8 4a4 4 0 0 0 8 0l6 3-2 5-3-1v9H7v-9l-3 1-2-5Z'],
  ['パルプ・紙', 'M5 3h9l5 5v13H5ZM14 3v6h5M9 13h6m-6 4h4'],
  ['化学', 'M9 3h6m-5 0v6L4 18q-1.5 3 2 3h12q3.5 0 2-3l-6-9V3M8 13q2-1 4 0t5 0'],
  ['医薬品', 'M4.5 12.5 12.5 4.5a5 5 0 0 1 7 7l-8 8a5 5 0 0 1-7-7ZM8 9l7 7'],
  ['石油・石炭製品', 'M12 2Q5 10 5 14a7 7 0 1 0 14 0Q19 10 12 2ZM9 14q0 3 3 3'],
  ['ゴム製品', 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0Z'],
  ['ガラス・土石製品', 'M3 5h18v14H3ZM3 12h18M9 5v7m6 0v7'],
  ['鉄鋼', 'M4 4h16v4h-6v8h6v4H4v-4h6V8H4Z'],
  ['非鉄金属', 'M2 18l3-8 6-5h9l2 7-6 6ZM5 10h9l6-5M14 10l2 8'],
  ['金属製品', 'M12 2l8.5 5v10L12 22l-8.5-5V7ZM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0Z'],
  ['機械', 'M10 3h4l.5 2 2 1 2-.5 2 3.5-1.5 1.5v3l1.5 1.5-2 3.5-2-.5-2 1-.5 2h-4l-.5-2-2-1-2 .5-2-3.5L5 13.5v-3L3.5 9l2-3.5 2 .5 2-1ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z'],
  ['電気機器', 'M5.5 5.5h13v13h-13ZM10 10h4v4h-4ZM9 3v2m6-2v2M9 19v2m6-2v2M3 9h2m-2 6h2m14-6h2m-2 6h2'],
  ['輸送用機器', 'M3 12l2-2 2-5h10l2 5 2 2v6H3ZM5 10h14M6 14h2m8 0h2M5 18v2m14-2v2'],
  ['精密機器', 'M19 12a7 7 0 1 1-14 0 7 7 0 1 1 14 0ZM8 6l1-4h6l1 4M8 18l1 4h6l1-4M12 9v3l2 1'],
  ['その他製品', 'M3 20V4h4l1 8 6-4v4l7-4v12ZM7 16h1m3 0h1m3 0h1'],
  ['電気・ガス業', 'M14 2 4 14h7l-1 8 10-12h-7Z'],
  ['陸運業', 'M4 17H2V6h12v11H8m6-8h4l4 5v3h-2m-6 0h2M8 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0Zm12 0a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z'],
  ['海運業', 'M6 11V6h12v5M12 3v3M6 18l-3-6 9-3 9 3-3 6M12 9v6M3 20q2 1 5-1 4 3 8 0 3 2 5 1'],
  ['空運業', 'M10 9V5q0-3 2-3t2 3v4l7 5v2l-7-2v4l2 2v1l-4-1-4 1v-1l2-2v-4l-7 2v-2Z'],
  ['倉庫・運輸関連業', 'M3 20V9l9-5 9 5v11ZM7 20v-9h10v9M7 15h10'],
  ['情報・通信業', 'M5 5a10 10 0 0 0 0 14M8 8a6 6 0 0 0 0 8M19 5a10 10 0 0 1 0 14M16 8a6 6 0 0 1 0 8M12 11v10'],
  ['卸売業', 'M12 2 21 7v10l-9 5-9-5V7ZM3 7l9 5 9-5M12 12v10M8 5l8 5v3'],
  ['小売業', 'M5 8h14l1 13H4ZM9 10V6a3 3 0 1 1 6 0v4'],
  ['銀行業', 'M3 9l9-6 9 6ZM6 12v5m6-5v5m6-5v5M3 20h18'],
  ['証券・商品先物取引業', 'M5 7v3m0 7v4M3 10h4v7H3ZM12 3v3m0 7v3M10 6h4v7h-4ZM19 6v3m0 7v3M17 9h4v7h-4Z'],
  ['保険業', 'M3 13a9 9 0 0 1 18 0q-3-3-6 0-3-3-6 0-3-3-6 0ZM12 2v2m0 8v7a2 2 0 0 1-4 0'],
  ['その他金融業', 'M5 5h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM3 10h18M7 15h3'],
  ['不動産業', 'M4 21V3h10v18Zm10-12h6v12h-6M8 8h2m-2 4h2m-1 5v4'],
  ['サービス業', 'M4 15a8 8 0 0 1 16 0ZM12 3v4m-2-4h4M2 20h20'],
])
const sectorTagPath = 'M3 3h8l10 10-8 8L3 11ZM7.5 6a1.5 1.5 0 1 0 0 3 1.5 1.5 0 1 0 0-3Z'
const unclassifiedPath = 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 12h.01'
const unclassifiedLabels = new Set(['未分類', 'その他', '0', 'other'])

// SIC の原分類名は保つ。専用の図柄がない分類も、未分類とは区別する。
const sicGlyphs = new Map([
  ['2080', '食料品'], ['2082', '食料品'], ['3674', '電気機器'],
  ['5331', '小売業'], ['7372', '情報・通信業'],
])

export function SectorIcon({ ticker, sector }: { ticker: string; sector?: string | null }) {
  const label = sector?.trim() || '未分類'
  const sic = /^(\d{4})\s/.exec(label)
  const glyph = sic ? sicGlyphs.get(sic[1]) : label.replace(/[･、]/g, '・')
  const path = sectorPaths.get(glyph ?? '') ?? (unclassifiedLabels.has(label.toLowerCase()) ? unclassifiedPath : sectorTagPath)
  return (
    <Popover>
      <PopoverTrigger
        aria-label={`${ticker} の業種：${label}`}
        className="group grid size-11 shrink-0 place-items-center rounded-lg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        type="button"
      >
        <svg
          aria-hidden="true"
          className="size-8 rounded-lg bg-surface-subtle p-1.5 text-primary-ink group-hover:bg-selection group-aria-expanded:ring-1 group-aria-expanded:ring-primary-ink"
          fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.8"
          viewBox="0 0 24 24"
        >
          <path d={path} />
        </svg>
      </PopoverTrigger>
      <PopoverContent
        aria-label="業種" className="w-auto max-w-64 px-3 py-2 type-body font-medium wrap-anywhere" side="top"
        onOpenAutoFocus={(event) => event.preventDefault()}
      >
        {label}
      </PopoverContent>
    </Popover>
  )
}
