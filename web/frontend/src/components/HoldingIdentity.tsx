import {
  Boxes, Building2, CarFront, Cog, Cpu, Factory, FlaskConical, HandHeart, HardHat,
  Landmark, Pickaxe, Pill, Plane, RadioTower, Shapes, Ship, ShoppingBasket, Truck, Wheat, Zap,
  type LucideIcon,
} from 'lucide-react'
import { createElement } from 'react'

import type { HoldingView } from '../api/types'
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'

// 図柄は近い業種で共用し、タップ時には台帳の業種名をそのまま表示する。
const sectorIcons = new Map<string, LucideIcon>([
  ['水産・農林業', Wheat], ['鉱業', Pickaxe], ['建設業', HardHat], ['食料品', Wheat],
  ['繊維製品', Factory], ['パルプ・紙', Factory], ['化学', FlaskConical], ['医薬品', Pill],
  ['石油・石炭製品', Factory], ['ゴム製品', Factory], ['ガラス・土石製品', Factory],
  ['鉄鋼', Factory], ['非鉄金属', Factory], ['金属製品', Factory],
  ['機械', Cog], ['電気機器', Cpu], ['輸送用機器', CarFront], ['精密機器', Cog], ['その他製品', Factory],
  ['電気・ガス業', Zap], ['陸運業', Truck], ['海運業', Ship], ['空運業', Plane], ['倉庫・運輸関連業', Boxes],
  ['情報・通信業', RadioTower], ['卸売業', Boxes], ['小売業', ShoppingBasket],
  ['銀行業', Landmark], ['証券・商品先物取引業', Landmark], ['保険業', Landmark], ['その他金融業', Landmark],
  ['不動産業', Building2], ['サービス業', HandHeart],
])

export function HoldingIdentity({ holding }: { holding: Pick<HoldingView, 'ticker' | 'company_name' | 'sector'> }) {
  const label = holding.sector.trim() || '未分類'
  const icon = sectorIcons.get(label.replace(/[･、]/g, '・')) ?? Shapes
  return (
    <div className="flex items-center gap-1.5">
      <Popover>
        <PopoverTrigger
          aria-label={`${holding.ticker} の業種：${label}`}
          className="grid size-11 shrink-0 place-items-center rounded-lg bg-surface-subtle text-primary-ink hover:bg-selection focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring data-open:bg-selection"
          type="button"
        >
          {createElement(icon, { 'aria-hidden': true, className: 'size-5' })}
        </PopoverTrigger>
        <PopoverContent aria-label="業種" className="w-auto max-w-64 px-3 py-2 text-sm font-medium wrap-anywhere" side="top">
          {label}
        </PopoverContent>
      </Popover>
      <div>
        <span className="font-mono font-semibold text-foreground">{holding.ticker}</span>
        {holding.company_name && (
          <span className="mt-0.5 line-clamp-2 w-[7em] whitespace-normal text-xs text-muted-foreground wrap-anywhere sm:w-[9em]">{holding.company_name}</span>
        )}
      </div>
    </div>
  )
}
