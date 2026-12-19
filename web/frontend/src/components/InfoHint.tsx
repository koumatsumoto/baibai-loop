import { useId, useState, type ReactNode } from 'react'
import { Info } from 'lucide-react'

import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'

interface InfoHintProps {
  label: string
  children: ReactNode
}

export function InfoHint({ label, children }: InfoHintProps) {
  const [open, setOpen] = useState(false)
  const name = `${label}の説明`
  const descriptionId = useId()
  return (
    <Popover onOpenChange={setOpen} open={open}>
      <PopoverTrigger
        aria-label={name}
        aria-describedby={open ? descriptionId : undefined}
        className="inline-flex size-11 shrink-0 items-center justify-center rounded-full text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        type="button"
      >
        <Info aria-hidden="true" className="size-3.5" />
      </PopoverTrigger>
      <PopoverContent
        aria-label={name}
        className="text-xs leading-relaxed font-normal text-foreground"
        // Text-only content does not need to take focus.
        onOpenAutoFocus={(event) => event.preventDefault()}
      >
        <div id={descriptionId}>{children}</div>
      </PopoverContent>
    </Popover>
  )
}
