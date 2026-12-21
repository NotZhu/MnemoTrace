import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { AlertCircle, Check, Loader2, RotateCw, User, X } from 'lucide-react'

import { PageEmptyState } from '../components/PageEmptyState'
import { ErrorBanner, ErrorState, PageHeader, Spinner } from '../components/ui'
import { useProfile, useProfileFacts, useRefreshProfile } from '../hooks/queries'
import { ApiError } from '../lib/api'
import { copy as t } from '../lib/copy'
import { formatDate } from '../lib/format'
import type { ProfileEntry, ProfileSection } from '../types'

const LABELS: Record<ProfileSection, string> = t.profile.sections

const REFRESH_ERROR_REASONS: Record<string, string> = {
  profile_input_too_large: '相关事实过多，暂无法整理',
  operation_timeout: '本次整理超时',
  invalid_model_output: '本次整理结果异常',
  inference_failed: '模型服务暂不可用',
  database_unavailable: '存储服务暂不可用',
  internal_error: '本次整理发生异常',
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function formatRefreshError(code: string | undefined, hasPrevious: boolean): string {
  const reason = (code && REFRESH_ERROR_REASONS[code]) ?? '本次整理未完成'
  return hasPrevious ? `${reason}，已保留上次画像` : `${reason}，请稍后重试`
}

function formatShortTime(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  const hour = String(date.getHours()).padStart(2, '0')
  const minute = String(date.getMinutes()).padStart(2, '0')
  return `${month}/${day} ${hour}:${minute}`
}

export function ProfileTag({ entry }: { entry: ProfileEntry }) {
  return (
    <span className="inline-flex items-center gap-2">
      <span className="text-sm leading-relaxed text-foreground whitespace-pre-wrap break-words">{entry.text}</span>
      {entry.fact_ids.length >= 2 && (
        <span
          className="shrink-0 rounded-full bg-ink-700/70 px-1.5 py-0.5 text-[11.5px] tabular-nums text-ghost"
          aria-label={`关联 ${entry.fact_ids.length} 条事实`}
        >
          ×{entry.fact_ids.length}
        </span>
      )}
    </span>
  )
}

function ProfileEvidencePopover({
  entry,
  align,
  placement,
  listMaxHeight,
  onClose,
}: {
  entry: ProfileEntry
  align: 'left' | 'right'
  placement: 'bottom' | 'top'
  listMaxHeight: number
  onClose: () => void
}) {
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const uniqueCount = new Set(entry.fact_ids).size
  const factsQuery = useProfileFacts(entry.fact_ids, true)
  const facts = factsQuery.data?.facts ?? []
  const failedCount = factsQuery.data?.failedFactIds.length ?? 0
  const missingCount = factsQuery.data ? Math.max(0, uniqueCount - facts.length - failedCount) : 0
  const loading = factsQuery.isLoading || (factsQuery.isFetching && !factsQuery.data)

  useEffect(() => {
    closeButtonRef.current?.focus({ preventScroll: true })
  }, [])

  return (
    <div
      data-profile-popover="true"
      data-align={align}
      data-placement={placement}
      role="dialog"
      aria-label="事实依据"
      className={`profile-popover absolute z-30 w-[min(380px,calc(100vw-3rem))] rounded-[18px] border border-line p-4 ${
        placement === 'top' ? 'bottom-[calc(100%+10px)]' : 'top-[calc(100%+10px)]'
      } ${align === 'right' ? 'right-0' : 'left-0'}`}
    >
      <div className="mb-2.5 flex items-center justify-between gap-2">
        <span className="text-xs text-ghost">关联 {uniqueCount} 条事实</span>
        <button
          ref={closeButtonRef}
          type="button"
          onClick={onClose}
          aria-label="关闭事实依据"
          className="grid h-6 w-6 shrink-0 place-items-center rounded-full bg-ink-700/70 text-ghost transition hover:bg-selected hover:text-foreground"
        >
          <X aria-hidden="true" className="h-3.5 w-3.5" />
        </button>
      </div>

      {loading && (
        <div role="status" className="flex items-center gap-2 py-3 text-xs text-ghost">
          <Loader2 aria-hidden="true" className="h-3.5 w-3.5 shrink-0 animate-spin text-brand-cyan motion-reduce:animate-none" />
          <span>正在读取事实依据…</span>
        </div>
      )}

      {!loading && factsQuery.isError && (
        <div className="space-y-2 py-1">
          <p role="alert" className="text-xs text-brand-rose">{errorMessage(factsQuery.error)}</p>
          <button
            type="button"
            onClick={() => { void factsQuery.refetch() }}
            className="rounded-full border border-line px-3 py-1 text-xs text-foreground transition hover:bg-selected"
          >
            重试
          </button>
        </div>
      )}

      {!loading && !factsQuery.isError && facts.length > 0 && (
        <ul
          className="space-y-2 overflow-y-auto pr-0.5"
          style={{ maxHeight: `${listMaxHeight}px` }}
        >
          {facts.map(fact => (
            <li key={fact.fact_id} className="rounded-xl border border-line/60 bg-ink/80 px-3 py-2.5">
              <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground">{fact.text}</p>
              <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] tabular-nums text-ghost">
                <span>{fact.source === 'manual' ? '手动添加' : '对话抽取'}</span>
                <span>{formatDate(fact.valid_at ?? fact.created_at)}</span>
              </div>
            </li>
          ))}
        </ul>
      )}

      {!loading && !factsQuery.isError && facts.length === 0 && failedCount === 0 && (
        <p className="py-2 text-xs text-ghost">关联事实已不存在（可能已被删除）。</p>
      )}

      {!loading && !factsQuery.isError && missingCount > 0 && facts.length > 0 && (
        <p className="mt-2 text-[11px] text-ghost">另有 {missingCount} 条关联事实已不存在（可能已被删除）。</p>
      )}

      {!loading && !factsQuery.isError && failedCount > 0 && (
        <div className="mt-2 flex items-center justify-between gap-2 rounded-xl border border-brand-rose/30 bg-brand-rose/10 px-3 py-2 text-xs text-brand-rose">
          <span>有 {failedCount} 条事实暂时无法读取</span>
          <button
            type="button"
            disabled={factsQuery.isFetching}
            onClick={() => { void factsQuery.retryFailed() }}
            className="shrink-0 font-medium underline underline-offset-2 disabled:opacity-50"
          >
            重试
          </button>
        </div>
      )}
    </div>
  )
}

export default function Profile() {
  const profile = useProfile()
  const refresh = useRefreshProfile()
  const [activeKey, setActiveKey] = useState<string | null>(null)
  const [popoverAlign, setPopoverAlign] = useState<'left' | 'right'>('left')
  const [popoverPlacement, setPopoverPlacement] = useState<'bottom' | 'top'>('bottom')
  const [popoverListMaxHeight, setPopoverListMaxHeight] = useState(256)
  const [doneLabel, setDoneLabel] = useState<string | null>(null)
  const wasRunningRef = useRef(false)
  const wasNeverGeneratedRef = useRef(false)
  const wallRef = useRef<HTMLDivElement>(null)
  const activeTriggerRef = useRef<HTMLButtonElement | null>(null)

  const closePopover = (restoreFocus: boolean) => {
    setActiveKey(null)
    if (restoreFocus) {
      const trigger = activeTriggerRef.current
      if (trigger?.isConnected) trigger.focus({ preventScroll: true })
    }
    activeTriggerRef.current = null
  }

  const data = profile.data
  const state = data?.refresh_status
  const running = ['queued', 'running'].includes(state ?? '') || refresh.isPending
  const failed = state === 'failed'
  const sections: [ProfileSection, ProfileEntry[]][] = data
    ? (Object.keys(LABELS) as ProfileSection[]).map(section => [section, data.profile?.[section] ?? []]) : []
  const visibleSections = sections.filter(([, entries]) => entries.length > 0)
  const empty = visibleSections.length === 0

  useEffect(() => {
    setActiveKey(null)
  }, [data?.updated_at])

  useEffect(() => {
    if (running) {
      if (!wasRunningRef.current) {
        wasNeverGeneratedRef.current = data?.profile === null
      }
      wasRunningRef.current = true
      setDoneLabel(null)
      return
    }
    if (failed || refresh.isError || profile.isError) {
      wasRunningRef.current = false
      setDoneLabel(null)
      return
    }
    if (!wasRunningRef.current) return
    wasRunningRef.current = false
    if (state === 'succeeded') {
      setDoneLabel(wasNeverGeneratedRef.current ? '已生成' : '已刷新')
    }
  }, [running, failed, state, refresh.isError, profile.isError, data?.profile])

  useEffect(() => {
    if (!doneLabel) return
    const timer = window.setTimeout(() => setDoneLabel(null), 1200)
    return () => window.clearTimeout(timer)
  }, [doneLabel])

  useEffect(() => {
    if (!activeKey || typeof document === 'undefined') return
    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null
      if (!target?.closest('[data-profile-popover]') && !target?.closest('[data-profile-pill]')) {
        closePopover(false)
      }
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closePopover(true)
    }
    document.addEventListener('mousedown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [activeKey])

  if (profile.isLoading) {
    return (
      <div className="flex flex-1 flex-col gap-6">
        <PageHeader title={t.profile.title} />
        <Spinner fullArea />
      </div>
    )
  }
  if (!data) {
    return (
      <div className="flex flex-1 flex-col gap-6">
        <PageHeader title={t.profile.title} />
        <ErrorState message={errorMessage(profile.error)} onRetry={() => { void profile.refetch() }} />
      </div>
    )
  }

  const refreshErrorText = refresh.error instanceof ApiError
    ? `刷新请求被拒绝：${refresh.error.message}`
    : `刷新请求未确认：${errorMessage(refresh.error)}`

  const inlineErrorText = refresh.isError && !running
    ? refreshErrorText
    : failed && !running
    ? formatRefreshError(data.refresh_error?.code, !empty)
    : null

  const neverGenerated = data.profile === null
  const showDone = !running && doneLabel !== null
  const actionLabel = running
    ? (neverGenerated ? '生成中…' : '刷新中…')
    : showDone
    ? doneLabel
    : failed && neverGenerated
    ? '重新生成'
    : neverGenerated
    ? '生成画像'
    : '刷新画像'

  const refreshButton = (
    <button
      type="button"
      data-profile-action="refresh"
      data-state={running ? 'running' : showDone ? 'done' : 'idle'}
      aria-label={actionLabel}
      data-tooltip={actionLabel}
      data-tooltip-side="left"
      disabled={running || profile.isError}
      onClick={() => refresh.mutate()}
      className="profile-refresh-btn"
    >
      {showDone ? (
        <Check aria-hidden="true" className="profile-refresh-check h-4 w-4 shrink-0" />
      ) : (
        <RotateCw
          aria-hidden="true"
          className={`h-4 w-4 shrink-0 ${running ? 'animate-spin text-brand-cyan motion-reduce:animate-none' : 'profile-refresh-icon'}`}
        />
      )}
      <span className="sr-only">{actionLabel}</span>
    </button>
  )

  // 空态与有数据态共用右上角悬浮操作位；空态主体仅展示居中图标与单行状态标题。
  if (empty) {
    const emptyTitle = running
      ? (state === 'queued' && data.next_retry_at
        ? `将于 ${formatShortTime(data.next_retry_at)} 自动重试`
        : (neverGenerated ? '正在生成画像…' : '正在刷新画像…'))
      : failed && neverGenerated
      ? '未能生成画像'
      : neverGenerated
      ? '尚未生成画像'
      : '当前没有可展示的画像条目'

    return (
      <div className="flex min-h-0 w-full flex-1 flex-col">
        <PageHeader title={t.profile.title} />
        {refreshButton}
        {profile.isError && (
          <div className="mb-4">
            <ErrorState message={errorMessage(profile.error)} onRetry={() => { void profile.refetch() }} />
          </div>
        )}
        {!running && inlineErrorText && (
          <div className="mb-4">
            <ErrorBanner message={inlineErrorText} />
          </div>
        )}
        <PageEmptyState
          title={emptyTitle}
          icon={<User aria-hidden="true" className="h-6 w-6" />}
        />
      </div>
    )
  }

  const timeStatusText = data.updated_at !== null ? `更新于 ${formatShortTime(data.updated_at)}` : ''
  const retryStatusText = running && state === 'queued' && data.next_retry_at
    ? `将于 ${formatShortTime(data.next_retry_at)} 自动重试`
    : ''

  let pillOrder = 0

  return (
    <div ref={wallRef} className="w-full space-y-8 pb-16">
      <PageHeader title={t.profile.title} />
      {refreshButton}

      {(timeStatusText || retryStatusText || inlineErrorText) && (
        <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2 pr-12">
          {timeStatusText && (
            <span className="text-[12.5px] tabular-nums text-ghost/80">
              {timeStatusText}
            </span>
          )}
          {retryStatusText && (
            <span
              role="status"
              className="inline-flex items-center rounded-full border border-line/70 bg-ink-700/80 px-2.5 py-0.5 text-xs tabular-nums text-ghost"
            >
              {retryStatusText}
            </span>
          )}
          {inlineErrorText && (
            <span
              role="alert"
              className="inline-flex items-center gap-1.5 rounded-full border border-brand-rose/30 bg-brand-rose/10 px-2.5 py-1 text-xs leading-snug text-brand-rose"
            >
              <AlertCircle aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
              <span>{inlineErrorText}</span>
            </span>
          )}
        </div>
      )}

      {profile.isError && <ErrorState message={errorMessage(profile.error)} onRetry={() => { void profile.refetch() }} />}

      <div className="space-y-9">
        {visibleSections.map(([section, entries]) => (
          <section key={section} className="space-y-3.5">
            <h2 className="pl-0.5 text-[15.5px] font-semibold tracking-[-0.015em] text-foreground">
              {LABELS[section]}
            </h2>
            <div className="flex flex-wrap gap-2.5">
              {entries.map((entry, index) => {
                const key = `${section}:${index}`
                const isActive = activeKey === key
                const delayMs = Math.min(pillOrder++ * 28, 360)
                return (
                  <div key={key} className="relative max-w-full">
                    <button
                      type="button"
                      data-profile-pill="true"
                      data-active={isActive ? 'true' : 'false'}
                      aria-expanded={isActive}
                      aria-haspopup="dialog"
                      style={{ '--pill-delay': `${delayMs}ms` } as CSSProperties}
                      onClick={(event) => {
                        if (isActive) {
                          closePopover(false)
                          return
                        }
                        activeTriggerRef.current = event.currentTarget
                        const rect = event.currentTarget.getBoundingClientRect?.()
                        const viewportWidth = typeof window !== 'undefined' && typeof window.innerWidth === 'number' ? window.innerWidth : 1280
                        const viewportHeight = typeof window !== 'undefined' && typeof window.innerHeight === 'number' ? window.innerHeight : 800
                        setPopoverAlign(rect && rect.left > viewportWidth - 400 ? 'right' : 'left')
                        if (rect && typeof rect.top === 'number' && typeof rect.bottom === 'number') {
                          const spaceBelow = viewportHeight - rect.bottom - 16
                          const spaceAbove = rect.top - 72
                          const nextPlacement = spaceBelow < 320 && spaceAbove > spaceBelow ? 'top' : 'bottom'
                          const available = nextPlacement === 'top' ? spaceAbove : spaceBelow
                          setPopoverPlacement(nextPlacement)
                          setPopoverListMaxHeight(Math.max(120, Math.min(256, Math.floor(available - 96))))
                        } else {
                          setPopoverPlacement('bottom')
                          setPopoverListMaxHeight(256)
                        }
                        setActiveKey(key)
                      }}
                      className="profile-pill"
                    >
                      <ProfileTag entry={entry} />
                    </button>
                    {isActive && (
                      <ProfileEvidencePopover
                        entry={entry}
                        align={popoverAlign}
                        placement={popoverPlacement}
                        listMaxHeight={popoverListMaxHeight}
                        onClose={() => closePopover(true)}
                      />
                    )}
                  </div>
                )
              })}
            </div>
          </section>
        ))}
      </div>
    </div>
  )
}
