import * as React from "react"

import { cn } from "@/lib/utils"

const badgeVariants = {
  secondary: "bg-secondary text-secondary-foreground",
  outline: "border-border text-foreground",
}

function Badge({
  className,
  variant,
  ...props
}: React.ComponentProps<"span"> & {
  variant: keyof typeof badgeVariants
}) {
  return (
    <span
      data-slot="badge"
      data-variant={variant}
      className={cn(
        "inline-flex h-5 w-fit shrink-0 items-center justify-center gap-1 overflow-hidden rounded-4xl border border-transparent px-2 py-0.5 text-xs font-medium whitespace-nowrap",
        badgeVariants[variant],
        className,
      )}
      {...props}
    />
  )
}

export { Badge }
