import { useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation } from '@tanstack/react-query'

import { api } from '../lib/api'
import { currentSession, isCurrentSession } from '../store/auth'
import { Button } from './ui'

export function SpaceCreationForm({ onCreated, onBack, fallbackAction }: {
  onCreated: (spaceId: string) => void
  onBack?: () => void
  fallbackAction?: ReactNode
}) {
  const nameId = useId()
  const [name, setName] = useState('')
  const submitting = useRef(false)
  const create = useMutation({ mutationFn: api.createSpace })

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedName = name.trim()
    if (!trimmedName || submitting.current) return

    const session = currentSession()
    submitting.current = true
    let space
    try {
      space = await create.mutateAsync(trimmedName)
    } catch {
      // 表单显示当前创建请求的错误。
      return
    } finally {
      submitting.current = false
    }
    if (isCurrentSession(session)) onCreated(space.space_id)
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-3" aria-busy={create.isPending}>
      <div className="space-y-1.5">
        <label htmlFor={nameId} className="block text-xs font-medium text-ghost">空间名称</label>
        <input id={nameId} className="input" autoFocus autoComplete="off" autoCorrect="off" spellCheck={false}
          required maxLength={128} value={name}
          disabled={create.isPending} onChange={(event) => setName(event.target.value)} />
      </div>
      {create.isError && <p role="alert" className="text-sm text-brand-rose">{create.error.message}</p>}
      <div className="flex flex-wrap items-center gap-2 pt-2">
        {onBack ? (
          <Button type="button" variant="ghost" className="mr-auto" disabled={create.isPending} onClick={onBack}>
            取消创建
          </Button>
        ) : fallbackAction}
        <Button type="submit" loading={create.isPending} disabled={!name.trim()}>创建并进入</Button>
      </div>
    </form>
  )
}
