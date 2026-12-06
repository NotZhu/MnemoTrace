import { useState } from 'react'
import { ArrowRight, ListTodo, RefreshCw, Search, X } from 'lucide-react'

import { Badge, Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { FilterSelect } from '../components/FilterSelect'
import { Modal } from '../components/Modal'
import { PageEmptyState } from '../components/PageEmptyState'
import {
  useOperationDetail,
  useOperationFactChanges,
  useOperationList,
} from '../hooks/queries'
import type {
  FactChange,
  OperationStatus,
  OperationSummary,
  RememberStage,
} from '../lib/api'
import { copy as t } from '../lib/copy'
import { formatDateTime } from '../lib/format'

type StatusFilter = 'all' | OperationStatus

const RESOURCE_ID = /^[0-9a-f]{32}$/

const STATUS_OPTIONS: { value: StatusFilter; label: string }[] = [
  { value: 'all', label: t.operations.statusAll },
  { value: 'queued', label: t.operations.status.queued },
  { value: 'running', label: t.operations.status.running },
  { value: 'succeeded', label: t.operations.status.succeeded },
  { value: 'failed', label: t.operations.status.failed },
]

function StatusBadge({ status }: { status: OperationStatus }) {
  if (status === 'failed') {
    return (
      <span className="inline-flex items-center gap-1 rounded-md bg-brand-rose/15 px-2 py-0.5 text-[11px] font-medium text-brand-rose">
        {t.operations.status.failed}
      </span>
    )
  }
  const tone = status === 'succeeded' ? 'live' : status === 'running' ? 'cyan' : 'user'
  return <Badge tone={tone}>{t.operations.status[status]}</Badge>
}

function stageLabel(stage?: RememberStage | null): string | null {
  if (!stage) return null
  return t.operations.stage[stage] ?? stage
}

export default function Operations() {
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [sessionDraft, setSessionDraft] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)

  const trimmedSession = sessionDraft.trim()
  const invalidSession = trimmedSession.length > 0 && !RESOURCE_ID.test(trimmedSession)
  const validSession = !invalidSession && trimmedSession.length > 0 ? trimmedSession : undefined

  const list = useOperationList({
    status: statusFilter === 'all' ? undefined : statusFilter,
    session_id: validSession,
  })

  const items = invalidSession ? [] : (list.data?.pages.flatMap((page) => page.items) ?? [])
  const hasFilters = statusFilter !== 'all' || trimmedSession.length > 0

  const clearFilters = () => {
    setStatusFilter('all')
    setSessionDraft('')
  }

  const resetControl = hasFilters ? (
    <button
      type="button"
      onClick={clearFilters}
      aria-label={t.operations.resetFilters}
      className="inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border border-control-line/60 bg-transparent px-3 py-2 text-sm font-semibold text-brand-cyan transition-colors hover:bg-action-hover hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
    >
      <X aria-hidden="true" className="h-4 w-4" /> {t.operations.resetFilters}
    </button>
  ) : null

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-6">
      <PageHeader title={t.operations.title} />

      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-[240px] flex-1 items-center gap-2 rounded-2xl border border-line bg-ink-700 px-3">
            <Search className="h-4 w-4 shrink-0 text-ghost" aria-hidden="true" />
            <input
              aria-label={t.operations.sessionFilterPlaceholder}
              aria-invalid={invalidSession}
              className="min-w-0 w-full bg-transparent py-2.5 text-sm outline-none placeholder:text-ghost/70"
              placeholder={t.operations.sessionFilterPlaceholder}
              value={sessionDraft}
              onChange={(event) => setSessionDraft(event.target.value)}
            />
            {sessionDraft.length > 0 && (
              <button
                type="button"
                aria-label={t.operations.clearSessionFilter}
                onClick={() => setSessionDraft('')}
                className="grid h-6 w-6 shrink-0 place-items-center rounded-full text-ghost transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
              >
                <X aria-hidden="true" className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <div className="ml-auto flex flex-wrap items-center gap-3">
            <FilterSelect
              label={t.operations.statusFilter}
              value={statusFilter}
              options={STATUS_OPTIONS}
              onChange={setStatusFilter}
            />
            <Button
              type="button"
              variant="ghost"
              disabled={invalidSession || list.isFetching}
              onClick={() => { void list.refetch() }}
            >
              <RefreshCw className={`h-4 w-4 ${list.isFetching ? 'animate-spin motion-reduce:animate-none' : ''}`} />
              {t.operations.refresh}
            </Button>
          </div>
        </div>

        {invalidSession && (
          <p role="alert" className="text-xs text-brand-rose">
            {t.operations.invalidSessionFilter}
          </p>
        )}
      </div>

      {!invalidSession && list.isError && (
        <ErrorState
          message={(list.error as Error).message}
          isRetrying={list.isFetching}
          onRetry={() => { void list.refetch() }}
        />
      )}

      {invalidSession ? (
        <PageEmptyState
          title={t.operations.noResultsTitle}
          hint={t.operations.invalidSessionFilter}
          icon={<Search className="h-6 w-6" />}
          footer={resetControl}
        />
      ) : list.isLoading && !list.data ? (
        <Spinner label={t.operations.loading} />
      ) : list.isError && !list.data ? null : items.length > 0 ? (
        <>
          <div className="space-y-3">
            {items.map((item) => (
              <OperationRow
                key={item.operation_id}
                item={item}
                onInspect={() => setSelectedId(item.operation_id)}
              />
            ))}
          </div>
          {list.hasNextPage && (
            <div className="flex justify-center">
              <Button
                type="button"
                variant="ghost"
                loading={list.isFetchingNextPage}
                disabled={list.isFetchingNextPage || list.isError}
                onClick={() => { void list.fetchNextPage() }}
              >
                {t.operations.loadMore}
              </Button>
            </div>
          )}
        </>
      ) : hasFilters ? (
        <PageEmptyState
          title={t.operations.noResultsTitle}
          hint={t.operations.noResultsHint}
          icon={<Search className="h-6 w-6" />}
          footer={resetControl}
        />
      ) : (
        <PageEmptyState
          title={t.operations.emptyTitle}
          hint={t.operations.emptyHint}
          icon={<ListTodo className="h-6 w-6" />}
        />
      )}

      <OperationDetailModal
        operationId={selectedId}
        onClose={() => setSelectedId(null)}
      />
    </div>
  )
}

function OperationRow({
  item,
  onInspect,
}: {
  item: OperationSummary
  onInspect: () => void
}) {
  const stage = stageLabel(item.error?.stage)

  return (
    <article className="card flex flex-wrap items-start justify-between gap-4 p-4 sm:p-5">
      <div className="min-w-0 flex-1 space-y-2">
        <div className="flex flex-wrap items-center gap-2.5">
          <StatusBadge status={item.status} />
          <code className="break-all text-xs text-slate-200">{item.operation_id}</code>
          <span className="text-xs text-ghost">{t.operations.attempts(item.attempts)}</span>
        </div>

        <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-ghost">
          <span>
            {t.operations.sessionLabel}：<code className="text-slate-300">{item.session_id}</code>
          </span>
          <span>
            {t.operations.createdAt}：{formatDateTime(item.created_at)}
          </span>
          <span>
            {t.operations.updatedAt}：{formatDateTime(item.updated_at)}
          </span>
          {item.next_retry_at && (
            <span className="text-brand-amber">
              {t.operations.nextRetryAt}：{formatDateTime(item.next_retry_at)}
            </span>
          )}
        </div>

        {item.error && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-brand-rose">
            {stage && <span>{t.operations.errorStage(stage)}</span>}
            <code>{item.error.code}</code>
          </div>
        )}
      </div>

      <Button type="button" variant="ghost" onClick={onInspect} className="shrink-0 text-xs">
        {t.operations.viewDetail}
      </Button>
    </article>
  )
}

function OperationDetailModal({
  operationId,
  onClose,
}: {
  operationId: string | null
  onClose: () => void
}) {
  const [includeSensitive, setIncludeSensitive] = useState(false)
  const detail = useOperationDetail(operationId)
  const status = detail.data?.status
  const changes = useOperationFactChanges(status === 'succeeded' ? operationId : null, includeSensitive)
  const changeItems = changes.data?.pages.flatMap((page) => page.items) ?? []
  const stage = stageLabel(detail.data?.error?.stage)

  return (
    <Modal open={Boolean(operationId)} onClose={onClose} title={t.operations.detailTitle}>
      <div className="max-h-[70dvh] space-y-5 overflow-y-auto pr-1">
        {detail.isLoading && !detail.data && <Spinner label={t.operations.detailLoading} />}
        {detail.isError && (
          <ErrorState
            message={(detail.error as Error).message}
            isRetrying={detail.isFetching}
            onRetry={() => { void detail.refetch() }}
          />
        )}

        {detail.data && (
          <div className="space-y-3 rounded-xl border border-line bg-ink-700/45 p-4 text-xs">
            <div className="flex flex-wrap items-center gap-2.5">
              <StatusBadge status={detail.data.status} />
              <span className="text-ghost">{t.operations.attempts(detail.data.attempts)}</span>
              {detail.data.message_ids && (
                <span className="text-slate-200">{t.operations.messagesCount(detail.data.message_ids.length)}</span>
              )}
              {typeof detail.data.fact_change_count === 'number' && (
                <span className="text-brand-cyan">{t.operations.factChangesCount(detail.data.fact_change_count)}</span>
              )}
            </div>

            <div className="space-y-1 text-ghost">
              <div className="break-all">
                {t.operations.operationIdLabel}：<code className="text-slate-200">{detail.data.operation_id}</code>
              </div>
              <div className="break-all">
                {t.operations.sessionLabel}：<code className="text-slate-200">{detail.data.session_id}</code>
              </div>
              <div>
                {t.operations.createdAt}：{formatDateTime(detail.data.created_at)}
              </div>
              <div>
                {t.operations.updatedAt}：{formatDateTime(detail.data.updated_at)}
              </div>
              {detail.data.next_retry_at && (
                <div className="text-brand-amber">
                  {t.operations.nextRetryAt}：{formatDateTime(detail.data.next_retry_at)}
                </div>
              )}
            </div>

            {detail.data.error && (
              <div className="rounded-lg border border-brand-rose/30 bg-brand-rose/10 px-3 py-2 text-brand-rose">
                {stage && <span className="mr-2">{t.operations.errorStage(stage)}</span>}
                <code>{detail.data.error.code}</code>
              </div>
            )}
          </div>
        )}

        {(status === 'queued' || status === 'running') && (
          <p role="status" className="py-4 text-center text-xs text-ghost">{t.operations.factChangesWaiting}</p>
        )}

        {status === 'succeeded' && (
          <section className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h4 className="text-sm font-medium text-foreground">{t.operations.factChangesTitle}</h4>
              <button
                type="button"
                role="switch"
                aria-checked={includeSensitive}
                onClick={() => setIncludeSensitive((value) => !value)}
                className="inline-flex min-h-[32px] select-none items-center gap-2 rounded-full text-xs text-ghost focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
              >
                <span aria-hidden="true" className="switch-track">
                  <span className="switch-thumb" />
                </span>
                <span>{t.operations.includeSensitive}</span>
              </button>
            </div>

            {changes.isError && (
              <ErrorState
                message={(changes.error as Error).message}
                isRetrying={changes.isFetching}
                onRetry={() => { void changes.refetch() }}
              />
            )}

            {changes.isLoading && <Spinner label={t.operations.factChangesLoading} />}
            {changeItems.length > 0 && (
              <div className="space-y-2.5">
                {changeItems.map((change, index) => (
                  <FactChangeRow key={`${change.fact_id}-${change.changed_at}-${index}`} change={change} />
                ))}
                {changes.hasNextPage && (
                  <div className="flex justify-center pt-1">
                    <Button
                      type="button"
                      variant="ghost"
                      loading={changes.isFetchingNextPage}
                      disabled={changes.isFetchingNextPage}
                      onClick={() => { void changes.fetchNextPage() }}
                    >
                      {t.operations.loadMoreChanges}
                    </Button>
                  </div>
                )}
              </div>
            )}
            {changes.isSuccess && changeItems.length === 0 && (
              <p className="py-4 text-center text-xs text-ghost">{t.operations.factChangesEmpty}</p>
            )}
          </section>
        )}
      </div>
    </Modal>
  )
}

function FactChangeRow({ change }: { change: FactChange }) {
  const beforeText = change.before
    ? t.operations.validityRange(formatDateTime(change.before.valid_at) || null, formatDateTime(change.before.invalid_at) || null)
    : t.operations.validityInitial
  const afterText = t.operations.validityRange(
    formatDateTime(change.after.valid_at) || null,
    formatDateTime(change.after.invalid_at) || null,
  )

  return (
    <div className="space-y-1.5 rounded-xl border border-line/75 bg-ink-700/35 p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <code className="break-all text-slate-200">{change.fact_id}</code>
        <time className="tabular-nums text-ghost">{formatDateTime(change.changed_at)}</time>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 text-ghost">
        <span>{beforeText}</span>
        <ArrowRight className="h-3 w-3 shrink-0 text-brand-cyan" aria-hidden="true" />
        <span className="text-slate-200">{afterText}</span>
      </div>
      {change.cutoff_triggers.length > 0 && (
        <div className="text-[11px] text-brand-amber">
          {t.operations.cutoffTriggersCount(change.cutoff_triggers.length)}
        </div>
      )}
    </div>
  )
}
