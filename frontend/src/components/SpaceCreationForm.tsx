import { useEffect, useId, useMemo, useRef, useState, type FormEvent } from 'react'
import { createPortal } from 'react-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Check, ChevronDown } from 'lucide-react'

import { qk } from '../hooks/queries'
import { api, type Space } from '../lib/api'
import { copy as t } from '../lib/copy'
import { currentSession, isCurrentSession } from '../store/auth'
import { Button } from './ui'

interface TimezoneOption {
  value: string
  label: string
  offset: string
}

const CURATED_TIMEZONES = [
  { value: 'UTC', label: '协调世界时 · UTC' },
  { value: 'Asia/Shanghai', label: '上海 · Asia/Shanghai' },
  { value: 'Asia/Tokyo', label: '东京 · Asia/Tokyo' },
  { value: 'Asia/Singapore', label: '新加坡 · Asia/Singapore' },
  { value: 'Asia/Hong_Kong', label: '香港 · Asia/Hong_Kong' },
  { value: 'America/New_York', label: '纽约 · America/New_York' },
  { value: 'America/Los_Angeles', label: '洛杉矶 · America/Los_Angeles' },
  { value: 'Europe/London', label: '伦敦 · Europe/London' },
  { value: 'Europe/Berlin', label: '柏林 · Europe/Berlin' },
  { value: 'Australia/Sydney', label: '悉尼 · Australia/Sydney' },
]

function timezoneOffset(timeZone: string, now: number): string {
  try {
    const parts = new Intl.DateTimeFormat('en-US', { timeZone, timeZoneName: 'shortOffset' })
      .formatToParts(now)
    const offset = parts.find(part => part.type === 'timeZoneName')?.value
    if (offset === 'GMT') return 'UTC+0'
    return offset?.startsWith('GMT') ? offset.replace('GMT', 'UTC') : ''
  } catch {
    // 不支持 shortOffset 时仍允许用户选择时区。
    return ''
  }
}

function buildTimezoneOptions(): TimezoneOption[] {
  const now = Date.now()
  const result = [
    { value: '', label: t.spaceSettings.timezoneDefault, offset: '' },
    ...CURATED_TIMEZONES.map(item => ({ ...item, offset: timezoneOffset(item.value, now) })),
  ]
  const seen = new Set(result.map(item => item.value))
  try {
    const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone
    if (localTz && !seen.has(localTz)) {
      seen.add(localTz)
      result.splice(1, 0, { value: localTz, label: localTz, offset: '' })
    }
    const supported = (Intl as typeof Intl & { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf?.('timeZone') ?? []
    for (const tz of supported) {
      if (seen.has(tz)) continue
      seen.add(tz)
      result.push({ value: tz, label: tz, offset: '' })
    }
  } catch {
    // 环境不支持 Intl.supportedValuesOf 时仅保留常用时区列表。
  }
  return result
}

export function SpaceCreationForm({ onCreated, onBack }: {
  onCreated: (spaceId: string) => void
  onBack: () => void
}) {
  const [timezone, setTimezone] = useState('')
  const [tzOpen, setTzOpen] = useState(false)
  const [tzQuery, setTzQuery] = useState('')
  const [tzPos, setTzPos] = useState<{ left: number; top?: number; bottom?: number } | null>(null)
  const tzTriggerRef = useRef<HTMLButtonElement>(null)
  const tzPopoverRef = useRef<HTMLDivElement>(null)
  const tzSearchRef = useRef<HTMLInputElement>(null)
  const nameId = useId()
  const [name, setName] = useState('')
  const submitting = useRef(false)
  const qc = useQueryClient()
  const create = useMutation({ mutationFn: (value: string) => api.createSpace(value, timezone.trim() || undefined) })

  const allTimezones = useMemo(() => tzOpen ? buildTimezoneOptions() : [], [tzOpen])
  const filteredTimezones = useMemo(() => {
    const kw = tzQuery.trim().toLowerCase()
    if (!kw) return allTimezones
    return allTimezones.filter((item) =>
      item.label.toLowerCase().includes(kw)
      || item.value.toLowerCase().includes(kw)
      || item.offset.toLowerCase().includes(kw),
    )
  }, [allTimezones, tzQuery])

  const selectedLabel = timezone ? timezone : t.spaceSettings.timezoneDefault

  useEffect(() => {
    if (!tzOpen) return
    const updatePosition = () => {
      const trigger = tzTriggerRef.current
      if (!trigger) return
      const rect = trigger.getBoundingClientRect()
      const popoverWidth = 260
      const estimatedHeight = 248
      const left = Math.max(12, Math.min(rect.left, window.innerWidth - popoverWidth - 12))
      const spaceBelow = window.innerHeight - rect.bottom - 12
      if (spaceBelow >= estimatedHeight) {
        setTzPos({ left, top: rect.bottom + 6 })
      } else {
        setTzPos({ left, bottom: Math.max(12, window.innerHeight - rect.top + 6) })
      }
    }
    updatePosition()
    tzSearchRef.current?.focus()

    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (tzTriggerRef.current?.contains(target) || tzPopoverRef.current?.contains(target)) return
      setTzOpen(false)
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        // 阻止原生 dialog 随时区列表一起关闭。
        event.preventDefault()
        event.stopPropagation()
        setTzOpen(false)
        tzTriggerRef.current?.focus()
      }
    }
    window.addEventListener('resize', updatePosition)
    document.addEventListener('mousedown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown, { capture: true })
    return () => {
      window.removeEventListener('resize', updatePosition)
      document.removeEventListener('mousedown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown, { capture: true })
    }
  }, [tzOpen])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedName = name.trim()
    if (!trimmedName || submitting.current) return

    const session = currentSession()
    submitting.current = true
    let space: Space
    try {
      space = await create.mutateAsync(trimmedName)
    } catch {
      // 表单显示当前创建请求的错误。
      return
    } finally {
      submitting.current = false
    }
    if (!isCurrentSession(session)) return
    const queryKey = qk.spaces(session.ownerId, session.consoleSessionId)
    await qc.cancelQueries({ queryKey, exact: true })
    if (!isCurrentSession(session)) return
    qc.setQueryData<Space[]>(queryKey, (previous = []) => [
      ...previous.filter(item => item.space_id !== space.space_id), space,
    ])
    // 切换会中止旧周期的请求，等选择器重新挂载后再核对完整列表。
    void qc.invalidateQueries({ queryKey, exact: true, refetchType: 'none' })
    onCreated(space.space_id)
  }

  const portalTarget = typeof document !== 'undefined'
    ? (tzTriggerRef.current?.closest('dialog') ?? document.body)
    : null

  return (
    <form onSubmit={submit} noValidate className="space-y-4" aria-busy={create.isPending}>
      <div className="space-y-1.5">
        <label htmlFor={nameId} className="block text-xs font-medium text-ghost">{t.spaceSettings.nameLabel}</label>
        <input
          id={nameId}
          className="h-9 w-full rounded-[10px] border border-line/55 bg-ink-700/75 px-3 text-base sm:text-[13px] text-foreground outline-none"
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
      <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
        <button
          ref={tzTriggerRef}
          type="button"
          className="space-tz-trigger"
          aria-haspopup="listbox"
          aria-expanded={tzOpen}
          aria-label={t.spaceSettings.timezoneLabel}
          disabled={create.isPending}
          onClick={() => {
            setTzQuery('')
            setTzOpen((open) => !open)
          }}
        >
          <span className="max-w-[148px] truncate">{selectedLabel}</span>
          <ChevronDown aria-hidden="true" className={`h-3.5 w-3.5 shrink-0 opacity-70 transition-transform ${tzOpen ? 'rotate-180' : ''}`} />
        </button>

        <div className="flex shrink-0 items-center gap-2">
          <Button type="button" variant="subtle" size="sm" disabled={create.isPending} onClick={onBack}>
            {t.common.cancel}
          </Button>
          <Button type="submit" variant="accent" size="sm" loading={create.isPending} disabled={!name.trim()}>
            {t.spaceSettings.enterSpace}
          </Button>
        </div>
      </div>

      {tzOpen && portalTarget && createPortal(
        <div
          ref={tzPopoverRef}
          role="dialog"
          aria-label={t.spaceSettings.timezoneLabel}
          className="space-tz-popover"
          style={tzPos ? {
            left: `${tzPos.left}px`,
            ...(tzPos.top !== undefined ? { top: `${tzPos.top}px` } : { bottom: `${tzPos.bottom}px` }),
          } : undefined}
        >
          <div className="space-tz-search-wrap">
            <input
              ref={tzSearchRef}
              type="text"
              value={tzQuery}
              onChange={(event) => setTzQuery(event.target.value)}
              placeholder={t.spaceSettings.timezoneSearchPlaceholder}
              aria-label={t.spaceSettings.timezoneSearchPlaceholder}
              className="space-tz-search"
            />
          </div>
          <div role="listbox" aria-label={t.spaceSettings.timezoneLabel} className="space-tz-list">
            {filteredTimezones.length > 0 ? filteredTimezones.map((item) => {
              const active = item.value === timezone
              return (
                <button
                  key={item.value || '__default__'}
                  type="button"
                  role="option"
                  aria-selected={active}
                  className={`space-tz-opt ${active ? 'active' : ''}`}
                  onClick={() => {
                    setTimezone(item.value)
                    setTzOpen(false)
                    tzTriggerRef.current?.focus()
                  }}
                >
                  <span className="truncate">{item.label}</span>
                  <span className="inline-flex shrink-0 items-center gap-1.5">
                    {item.offset && <span className="space-tz-offset">{item.offset}</span>}
                    {active && <Check aria-hidden="true" className="h-3.5 w-3.5 text-brand-cyan" />}
                  </span>
                </button>
              )
            }) : (
              <div className="py-3 text-center text-xs text-ghost/75">{t.spaceSettings.timezoneNoMatch}</div>
            )}
          </div>
        </div>,
        portalTarget,
      )}
    </form>
  )
}
