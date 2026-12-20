import type { ReactNode } from 'react'

interface PageStateProps {
  message: string
  children?: ReactNode
}

export function PageState({ message, children }: PageStateProps) {
  return (
    <main className="mx-auto grid min-h-[60vh] max-w-5xl place-items-center px-6 text-center">
      <div>
        <h1 className="mt-2 type-page">{message}</h1>
        {children}
      </div>
    </main>
  )
}
