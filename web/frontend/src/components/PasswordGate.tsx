import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { KeyRound } from 'lucide-react'

import { getViewPassword, setViewPassword, subscribeAuthRequired } from '../api/auth'
import { noticeForAuthRequired, resolveViewPasswordSubmit } from '../lib/password'
import { BrandMark } from './BrandMark'
import { Button } from './ui/button'
import { Input } from './ui/input'

interface PasswordFormProps {
  value: string
  notice: string | null
  onValueChange: (value: string) => void
  onSubmit: (event: FormEvent) => void
}

export function PasswordForm({ value, notice, onValueChange, onSubmit }: PasswordFormProps) {
  return (
    <main className="grid min-h-screen place-items-center bg-background px-6">
      <form className="grid w-full max-w-sm gap-5 rounded-2xl border bg-card p-6 shadow-sm" onSubmit={onSubmit}>
        <div className="grid gap-4">
          <div className="flex items-center gap-2.5 type-heading tracking-tight">
            <BrandMark />
            <span>Baibai Loop</span>
          </div>
          <div className="grid gap-1.5">
            <div className="flex items-center gap-2">
              <KeyRound className="size-4 text-primary-ink" aria-hidden="true" />
              <label className="type-heading" htmlFor="view-password">閲覧パスワード</label>
            </div>
            <p className="type-body text-muted-foreground">閲覧を続けるにはパスワードを入力してください。</p>
          </div>
        </div>
        <Input
          id="view-password"
          autoComplete="current-password"
          autoFocus
          onChange={(event) => onValueChange(event.target.value)}
          type="password"
          value={value}
        />
        {notice !== null && <p className="type-body text-destructive" role="alert">{notice}</p>}
        <Button disabled={value.trim() === ''} type="submit">続行</Button>
      </form>
    </main>
  )
}

interface PasswordGateProps {
  children: ReactNode
}

// Showing the form unmounts the protected pages; unlocking mounts them with the new password.
export function PasswordGate({ children }: PasswordGateProps) {
  const [locked, setLocked] = useState(() => {
    // Every protected API requires a bearer password. With none stored, do not
    // mount a page that can only return 401 and then switch to the prompt.
    try { return !getViewPassword() } catch { return false }
  })
  const [value, setValue] = useState('')
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(
    () =>
      subscribeAuthRequired((reason) => {
        setLocked(true)
        setValue('')
        setNotice(noticeForAuthRequired(reason))
      }),
    [],
  )

  function handleSubmit(event: FormEvent) {
    event.preventDefault()
    const result = resolveViewPasswordSubmit(value)
    if (!result.ok) {
      setNotice(result.notice)
      return
    }
    setViewPassword(result.password)
    setValue('')
    setNotice(null)
    setLocked(false)
  }

  if (locked) {
    return <PasswordForm notice={notice} onSubmit={handleSubmit} onValueChange={setValue} value={value} />
  }

  return children
}
