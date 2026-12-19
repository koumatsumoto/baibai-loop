import { useEffect, useState } from 'react'

const LOADING_DELAY_MS = 200

// Only the indicator waits. The page reads can render the result immediately.
export function LoadingIndicator({ label, compact = false }: { label: string; compact?: boolean }) {
  const [visible, setVisible] = useState(false)

  useEffect(() => {
    const timer = setTimeout(() => setVisible(true), LOADING_DELAY_MS)
    return () => clearTimeout(timer)
  }, [])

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
