import { CircleAlert } from "lucide-react"

import { cn } from "@/lib/utils"

interface AlertProps {
  title: string
  description?: string
  className?: string
}

export function Alert({ title, description, className }: AlertProps) {
  return (
    <div
      role="alert"
      className={cn(
        "grid w-full grid-cols-[auto_1fr] gap-x-2 gap-y-0.5 rounded-lg border bg-card px-2.5 py-2 text-left text-sm text-destructive",
        className
      )}
    >
      <CircleAlert aria-hidden="true" className={cn(description !== undefined && "row-span-2", "size-4 translate-y-0.5")} />
      <div className="font-medium">{title}</div>
      {description !== undefined && <div className="text-balance text-destructive/90 md:text-pretty">{description}</div>}
    </div>
  )
}
