import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'

const LOADING_DELAY_MS = 200

const RouteLoadingDeadline = createContext<number | undefined>(undefined)

// A lazy route and its first data read share the same short delay.
export function RouteLoadingScope({ children }: { children: ReactNode }) {
  const [deadline] = useState(() => performance.now() + LOADING_DELAY_MS)
  return <RouteLoadingDeadline value={deadline}>{children}</RouteLoadingDeadline>
}

// Only the indicator waits. The page reads can render the result immediately.
export function LoadingIndicator({ label, compact = false, fromRouteStart = true }: {
  label: string; compact?: boolean; fromRouteStart?: boolean
}) {
  const routeDeadline = useContext(RouteLoadingDeadline)
  const deadline = fromRouteStart ? routeDeadline : undefined
  const [visible, setVisible] = useState(() => deadline !== undefined && performance.now() >= deadline)

  useEffect(() => {
    if (visible) return
    const remaining = deadline === undefined ? LOADING_DELAY_MS : Math.max(0, deadline - performance.now())
    const timer = setTimeout(() => setVisible(true), remaining)
    return () => clearTimeout(timer)
  }, [deadline, visible])

  return (
    <span className={compact ? 'inline-grid size-4 place-items-center' : 'grid min-h-28 place-items-center'} role="status">
      {visible && (
        <>
          <span aria-hidden="true" className={`${compact ? 'size-4' : 'size-7'} rounded-full border-2 border-current border-r-transparent text-primary-ink motion-safe:animate-spin`} />
          <span className="sr-only">{label}</span>
        </>
      )}
    </span>
  )
}

// Keep the status in the same space under the visible layout navigation.
export function LoadingPage({ label }: { label: string }) {
  return (
    <main className="grid min-h-[60vh] place-items-center bg-background px-6">
      <LoadingIndicator label={label} />
    </main>
  )
}
