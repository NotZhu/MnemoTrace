import { useId, useRef, useState, type FormEvent } from 'react'
import { useMutation } from '@tanstack/react-query'

import { api } from '../lib/api'
import { currentSession, isCurrentSession } from '../store/auth'
import { Button } from './ui'

export function SpaceCreationForm({ onCreated, onBack }: {
  onCreated: (spaceId: string) => void
  onBack: () => void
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
    <form onSubmit={submit} noValidate className="space-y-4" aria-busy={create.isPending}>
      <div className="space-y-1.5">
        <label htmlFor={nameId} className="block text-xs font-medium text-ghost">空间名称</label>
        <input
          id={nameId}
          className="h-9 w-full rounded-[10px] border border-line/55 bg-ink-700/75 px-3 text-[13px] text-foreground outline-none"
          autoFocus
          autoComplete="off"
          autoCorrect="off"
          spellCheck={false}
          required
          maxLength={128}
          value={name}
          disabled={create.isPending}
          onChange={(event) => setName(event.target.value)}
        />
      </div>
      {create.isError && <p role="alert" className="text-xs text-brand-rose">{create.error.message}</p>}
      <div className="flex flex-wrap items-center justify-end gap-2 pt-0.5">
        <Button type="button" variant="ghost" className="settings-cancel-btn !h-8 !rounded-[10px] !px-3.5 !py-0 !text-xs" disabled={create.isPending} onClick={onBack}>
          取消
        </Button>
        <Button type="submit" className="settings-primary-btn !h-8 !rounded-[10px] !px-3.5 !py-0 !text-xs" loading={create.isPending} disabled={!name.trim()}>进入</Button>
      </div>
    </form>
  )
}
