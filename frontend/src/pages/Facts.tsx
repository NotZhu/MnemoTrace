import { useRef, useState } from 'react'
import { FileSearch, Loader2, Search, ShieldAlert, Trash2, X } from 'lucide-react'

import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { PageEmptyState } from '../components/PageEmptyState'
import { FilterSelect } from '../components/FilterSelect'
import { CategoryBadges, CategoryFilter } from '../components/CategoryEditor'
import { ConfirmDialog, Modal } from '../components/Modal'
import { toast } from '../components/Toast'
import {
  useDeleteFact,
  useFactSources,
  useFacts,
} from '../hooks/queries'
import { useDebouncedSearch } from '../hooks/useDebouncedSearch'
import type { FactItem, FactState } from '../lib/api'
import { savedCategories } from '../lib/categories'
import { copy as t } from '../lib/copy'
import { formatDateTime } from '../lib/format'
import { useSpacePreference } from '../store/preferences'

function factTimestamp(iso: string): bigint {
  // API 时间精确到微秒，Date.parse 会截去毫秒以下的位数。
  const fraction = /\.\d{3}(\d{1,3})/.exec(iso)?.[1] ?? ''
  return BigInt(Date.parse(iso)) * 1000n + BigInt(fraction.padEnd(3, '0'))
}

function factValidity(fact: FactItem, evaluatedAt: bigint): keyof typeof t.facts.validity {
  if (fact.invalid_at !== null && factTimestamp(fact.invalid_at) <= evaluatedAt) return 'expired'
  if (fact.valid_at !== null && factTimestamp(fact.valid_at) > evaluatedAt) return 'upcoming'
  return 'current'
}

export default function Facts() {
  const deleteFact = useDeleteFact()

  const [q, setQ] = useState('')
  const [composing, setComposing] = useState(false)
  const searchQuery = useDebouncedSearch(q, composing, 250)
  const searchInput = useRef<HTMLInputElement>(null)
  const [state, setState] = useSpacePreference('facts', 'state')
  const [categories, setCategories] = useSpacePreference('facts', 'categories')
  const [hideSensitive, setHideSensitive] = useSpacePreference('facts', 'hideSensitive')
  const [sourceOf, setSourceOf] = useState<FactItem | null>(null)
  const [confirmFact, setConfirmFact] = useState<FactItem | null>(null)

  const trimmedQuery = searchQuery.trim()
  const list = useFacts({
    state,
    labels: categories.length ? categories : undefined,
    include_sensitive: !hideSensitive,
    q: trimmedQuery || undefined,
  })
  const facts = list.data?.pages.flatMap(page => {
    const evaluatedAt = factTimestamp(page.evaluated_at)
    return page.items.map(fact => ({ fact, validity: factValidity(fact, evaluatedAt) }))
  }) ?? []
  const listError = list.error?.message ?? list.paginationError
  const sourceQuery = useFactSources(sourceOf?.source_message_ids ?? [], Boolean(sourceOf))
  const sourceMessages = sourceQuery.data?.messages ?? []
  const failedSources = sourceQuery.data?.failedMessageIds.length ?? 0
  const sourceError = sourceQuery.error ? `来源读取失败：${sourceQuery.error.message}`
    : failedSources ? t.facts.sourceLoadFailed(failedSources) : null
  const sourcePredicate = sourceOf?.relation?.predicate
  const hasMore = Boolean(list.hasNextPage && !list.isFetchNextPageError)
  const hasFilters = Boolean(q.trim() || categories.length || state !== 'current')
  const clearFilters = () => {
    setQ('')
    setComposing(false)
    setCategories([])
    setState('current')
    searchInput.current?.focus()
  }
  const resetControl = hasFilters ? (
    <button type="button" onClick={clearFilters} aria-label={t.facts.resetFilters}
      className="inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border border-control-line/60 bg-transparent px-3 py-2 text-sm font-semibold text-brand-cyan transition-colors hover:bg-action-hover hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan">
      <X aria-hidden="true" className="h-4 w-4" /> {t.facts.resetFilters}
    </button>
  ) : null

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-6">
      <PageHeader title={t.facts.title} />
      {listError && (
        <ErrorState
          message={listError}
          isRetrying={list.isFetching}
          onRetry={() => { void (list.isFetchNextPageError && !list.paginationError ? list.fetchNextPage() : list.refetch()) }}
        />
      )}

      <div className="flex min-h-0 flex-1 flex-col gap-3">
        <div className="grid items-center gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
          <div aria-busy={list.isFetching} className="flex h-14 min-w-0 items-center gap-2 rounded-2xl border border-line bg-ink-700 pl-4 pr-2">
            {list.isFetching
              ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-ghost motion-reduce:animate-none" />
              : <Search className="h-4 w-4 shrink-0 text-ghost" />}
            <input
              ref={searchInput}
              aria-label={t.facts.searchPlaceholder}
              className="h-full min-w-0 w-full bg-transparent py-3 text-base outline-none placeholder:text-ghost/70"
              placeholder={t.facts.searchPlaceholder}
              value={q}
              onCompositionStart={() => setComposing(true)}
              onCompositionEnd={() => setComposing(false)}
              onChange={(e) => setQ(e.target.value)}
            />
            {q.length > 0 && (
              <button
                type="button"
                aria-label={t.facts.clearSearch}
                title={t.facts.clearSearch}
                onClick={() => {
                  setQ('')
                  setComposing(false)
                  searchInput.current?.focus()
                }}
                className="grid h-6 w-6 shrink-0 place-items-center rounded-full text-ghost transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
              >
                <X aria-hidden="true" className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-x-6 gap-y-3 pr-3 pt-1">
          <CategoryFilter value={categories} onChange={setCategories} />
          <FilterSelect label={t.facts.statusFilter} value={state} onChange={(value) => setState(value as FactState)}
            options={[
              { value: 'current', label: t.facts.currentOnly },
              { value: 'history', label: t.facts.historyOnly },
              { value: 'all', label: t.facts.allStatuses },
            ]} />
          <button
            type="button"
            role="switch"
            aria-checked={hideSensitive}
            aria-label={t.facts.hideSensitive}
            onClick={() => setHideSensitive((value) => !value)}
            className="inline-flex min-h-[38px] select-none items-center gap-2.5 rounded-full text-sm text-ghost focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
            {t.facts.hideSensitive}
          </button>
        </div>
        <div className="flex flex-1 flex-col" aria-busy={list.isFetching}>
          {!list.data ? (listError ? null : <Spinner fullArea />) : facts.length ? (
            <>
              {list.isPlaceholderData && <p role="status" className="px-4 py-2 text-xs text-ghost">{t.facts.updating}</p>}
              <ul className="divide-y divide-line">
                {facts.map(({ fact, validity }) => {
                  const timestamp = formatDateTime(fact.valid_at ?? fact.recorded_at)
                  const invalidAt = formatDateTime(fact.invalid_at)
                  const labels = savedCategories(fact.labels)
                  return (
                    <li key={fact.fact_id} className="group flex flex-col gap-3 px-4 py-4 sm:flex-row sm:items-center sm:gap-5 sm:px-5">
                      <div className="min-w-0 flex-1 break-words">
                        <div className={validity === 'expired' ? 'text-sm leading-relaxed text-ghost line-through' : 'text-sm leading-relaxed text-slate-100'}>
                          {fact.text}
                        </div>
                        <div className="mt-2 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 text-xs text-ghost">
                          <span className={`inline-flex items-center gap-1.5 ${validity === 'current' ? 'font-medium text-brand-mint' : 'text-ghost'}`}>
                            <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-current" />
                            {t.facts.validity[validity]}
                          </span>
                          {timestamp && <time className="tabular-nums">{timestamp}</time>}
                          {fact.sensitive && (
                            <span className="inline-flex items-center gap-1 rounded bg-brand-rose/15 px-1.5 py-px text-brand-rose">
                              <ShieldAlert className="h-3 w-3" /> {t.facts.sensitive}
                            </span>
                          )}
                          <CategoryBadges categories={labels} />
                          {invalidAt && <span>{t.facts.invalidAt(invalidAt)}</span>}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center justify-end gap-1">
                        {fact.source_message_ids.length > 0 && (
                          <button
                            type="button"
                            onClick={() => setSourceOf(fact)}
                            className="grid h-8 w-8 place-items-center rounded-lg text-ghost transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                            aria-label={t.facts.viewSource}
                            title={t.facts.viewSource}
                          >
                            <FileSearch className="h-4 w-4" />
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => setConfirmFact(fact)}
                          className="grid h-8 w-8 place-items-center rounded-lg text-ghost transition hover:bg-selected hover:text-brand-rose focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                          aria-label={t.common.delete}
                          title={t.common.delete}
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    </li>
                  )
                })}
              </ul>
              {hasMore && (
                <div className="flex justify-center border-t border-line py-3">
                  <Button
                    variant="ghost"
                    loading={list.isFetchingNextPage}
                    disabled={list.isPlaceholderData || list.isFetching || Boolean(listError)}
                    onClick={() => { void list.fetchNextPage() }}
                  >
                    {t.facts.loadMore}
                  </Button>
                </div>
              )}
            </>
          ) : listError ? null : list.isPlaceholderData || !list.isSuccess ? <Spinner fullArea /> : (
            <PageEmptyState title={t.facts.emptyTitle} hint={hasFilters ? t.facts.noResultsHint : t.facts.emptyHint} footer={resetControl} />
          )}
        </div>
      </div>

      {/* 溯源（source_message_ids）：按消息标识独立读取原文 */}
      <Modal open={!!sourceOf} title={t.facts.sourceTitle} onClose={() => setSourceOf(null)}>
        {sourceOf && (
          <div className="space-y-4">
            {sourceError && (
              <ErrorState
                message={sourceError}
                isRetrying={sourceQuery.isFetching}
                onRetry={() => { void sourceQuery.retryFailed() }}
                retryLabel={failedSources ? t.facts.retryFailedSources : undefined}
              />
            )}
            {sourceQuery.isLoading ? (
              <Spinner />
            ) : sourceMessages.length ? (
              <div className="space-y-3">
                <p className="text-sm text-ghost">{t.facts.sourceFrom(sourceMessages.length)}</p>
                {sourceMessages.map((message) => (
                  <div key={message.message_id} className="rounded-[20px] border border-line bg-ink-900/50 p-4">
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-ghost">
                      <div className="flex flex-wrap items-center gap-2">
                        <span>{t.conversations.roles[message.role]}</span>
                        <time className="shrink-0 tabular-nums text-brand-cyan">
                          {formatDateTime(message.event_time ?? message.recorded_at)}
                        </time>
                      </div>
                      <div className="ml-auto flex min-w-0 flex-wrap justify-end gap-2">
                        <span aria-label={`${t.facts.sessionLabel}：${message.session_id}`} className="rounded-md bg-ink-700/60 px-2 py-0.5 font-mono text-xs">{message.session_id}</span>
                        {sourcePredicate && (
                          <span title={`${t.facts.relationLabel}：${sourcePredicate}`} aria-label={`${t.facts.relationLabel}：${sourcePredicate}`} className="rounded-md bg-ink-700/60 px-2 py-0.5 font-mono text-xs">{sourcePredicate}</span>
                        )}
                      </div>
                    </div>
                    <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-100">
                      {message.content}
                    </p>
                  </div>
                ))}
              </div>
            ) : !sourceError && <p className="text-sm text-ghost">{t.facts.sourceMissing}</p>}
          </div>
        )}
      </Modal>

      {/* 删除 */}
      <ConfirmDialog
        open={!!confirmFact}
        title={t.facts.deleteTitle}
        danger
        confirmLabel={t.common.delete}
        loading={deleteFact.isPending}
        body={
          <div className="space-y-3">
            <p>{t.facts.deleteBody}</p>
            {confirmFact && (
              <p className="rounded-lg border border-brand-rose/25 bg-brand-rose/10 px-3 py-2 text-brand-rose">
                {t.facts.deleteTarget(confirmFact.text)}
              </p>
            )}
          </div>
        }
        onClose={() => setConfirmFact(null)}
        onConfirm={() => {
          if (!confirmFact) return
          deleteFact.mutate(confirmFact.fact_id, {
            onSuccess: () => {
              toast.success(t.facts.deleted)
              setConfirmFact(null)
            },
            onError: (e) => toast.error(String((e as Error).message)),
          })
        }}
      />
    </div>
  )
}
