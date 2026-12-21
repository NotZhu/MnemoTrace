import { useRef, useState } from 'react'
import { Loader2, Search, ShieldAlert, Trash2, X } from 'lucide-react'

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
import { useScrollFade } from '../hooks/useScrollFade'
import type { FactItem, FactState } from '../lib/api'
import { savedCategories } from '../lib/categories'
import { copy as t } from '../lib/copy'
import { factTimestamp, factValidity } from '../lib/factValidity'
import { formatDateTime, formatSourceLoadError, splitStamp } from '../lib/format'
import { useSpacePreference } from '../store/preferences'

const FACT_COLLAPSE_MS = 240

export default function Facts() {
  const deleteFact = useDeleteFact({ invalidateDelayMs: FACT_COLLAPSE_MS })

  const [q, setQ] = useState('')
  const [composing, setComposing] = useState(false)
  const searchQuery = useDebouncedSearch(q, composing, 250)
  const searchInput = useRef<HTMLInputElement>(null)
  const [state, setState] = useSpacePreference('facts', 'state')
  const [categories, setCategories] = useSpacePreference('facts', 'categories')
  const [hideSensitive, setHideSensitive] = useSpacePreference('facts', 'hideSensitive')
  const [sourceOf, setSourceOf] = useState<FactItem | null>(null)
  const [confirmFact, setConfirmFact] = useState<FactItem | null>(null)
  const [collapsingIds, setCollapsingIds] = useState<readonly string[]>([])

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
  const sourceError = formatSourceLoadError(sourceQuery.error, failedSources, t.facts.sourceLoadFailed)
  const hasMore = Boolean(list.hasNextPage && !list.isFetchNextPageError)
  const listScrollRef = useScrollFade<HTMLDivElement>(`${facts.length}:${hasMore ? 1 : 0}`)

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

      <div className="flex min-h-0 flex-1 flex-col gap-2">
        <div aria-busy={list.isFetching} className="flex h-[50px] min-w-0 shrink-0 items-center gap-2.5 rounded-[14px] border border-line/70 bg-ink-800 pl-3.5 pr-2.5 shadow-card transition-colors focus-within:border-brand-cyan">
            {list.isFetching
              ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-ghost motion-reduce:animate-none" />
              : <Search className="h-4 w-4 shrink-0 text-ghost" />}
            <input
              ref={searchInput}
              aria-label={t.facts.searchPlaceholder}
              placeholder={t.facts.searchPlaceholder}
              className="h-full min-w-0 w-full bg-transparent py-2.5 text-base sm:text-[15px] text-foreground outline-none placeholder:text-ghost/70"
              value={q}
              onCompositionStart={() => setComposing(true)}
              onCompositionEnd={() => setComposing(false)}
              onChange={(e) => setQ(e.target.value)}
            />
            {q.length > 0 && (
              <button
                type="button"
                aria-label={t.facts.clearSearch}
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
        <div className="relative flex shrink-0 flex-wrap items-center justify-end gap-x-1 gap-y-1">
          <CategoryFilter value={categories} onChange={setCategories} />
          <FilterSelect label={t.facts.statusFilter} value={state} onChange={(value) => setState(value as FactState)}
            options={[
              { value: 'all', label: t.facts.allStatuses },
              { value: 'current', label: t.facts.currentOnly },
              { value: 'history', label: t.facts.historyOnly },
            ]} />
          <button
            type="button"
            role="switch"
            aria-checked={hideSensitive}
            aria-label={t.facts.hideSensitive}
            onClick={() => setHideSensitive((value) => !value)}
            className="inline-flex h-8 shrink-0 select-none items-center gap-2 rounded-full px-2 text-sm font-medium text-ghost transition-colors hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
          >
            <span>{t.facts.hideSensitive}</span>
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
          </button>
        </div>
        <div className="mt-1.5 flex min-h-0 flex-1 flex-col" aria-busy={list.isFetching}>
          {!list.data ? (listError ? null : <Spinner fullArea />) : facts.length ? (
            <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-[16px] border border-line/60 bg-ink-800/85 shadow-card">
              <div ref={listScrollRef} className="scroll-fade min-h-0 flex-1 overflow-y-auto px-3 py-2">
              {list.isPlaceholderData && <p role="status" className="sr-only">{t.facts.updating}</p>}
              <ul className="divide-y divide-line/35">
                {facts.map(({ fact, validity }) => {
                  const createdFull = formatDateTime(fact.created_at)
                  const createdDate = splitStamp(createdFull).date
                  const validDate = fact.valid_at ? splitStamp(formatDateTime(fact.valid_at)).date : ''
                  const showOccurred = Boolean(validDate && validDate !== createdDate)
                  const invalidFull = formatDateTime(fact.invalid_at)
                  const invalidDate = splitStamp(invalidFull).date
                  const labels = savedCategories(fact.labels)
                  const hasSources = fact.source_message_ids.length > 0
                  const factContent = (
                    <div className="flex min-w-0 flex-1 flex-wrap items-start gap-x-3.5 gap-y-[5px] max-[480px]:gap-2">
                      <div className="min-w-0 flex-[1_1_14rem]">
                        <div className="flex min-w-0 items-center gap-2">
                          {validity !== 'current' && (
                            <span className="inline-flex shrink-0 items-center gap-1 text-[11px] text-ghost/70">
                              <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-current" />
                              {t.facts.validity[validity]}
                            </span>
                          )}
                          <span
                            className={
                              validity === 'expired'
                                ? 'min-w-0 flex-1 break-words text-[13.5px] leading-relaxed text-ghost/70 line-through'
                                : 'min-w-0 flex-1 break-words text-[13.5px] leading-relaxed text-foreground'
                            }
                          >
                            {fact.text}
                          </span>
                        </div>
                        {(fact.sensitive || labels.length > 0) && (
                          <div className="mt-[5px] flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px]">
                            {fact.sensitive && (
                              <span className="inline-flex items-center gap-1 rounded-full bg-brand-rose/15 px-2 py-px text-[11px] text-brand-rose">
                                <ShieldAlert className="h-3 w-3" /> {t.facts.sensitive}
                              </span>
                            )}
                            <CategoryBadges categories={labels} />
                          </div>
                        )}
                      </div>
                      <div className="ml-auto flex max-w-full shrink-0 items-center gap-2.5 overflow-x-auto whitespace-nowrap pt-0.5 text-[11.5px] text-ghost/80 max-[480px]:gap-[5px] max-[480px]:text-[10px]">
                        {showOccurred && (
                          <time dateTime={fact.valid_at ?? undefined} className="shrink-0 tabular-nums text-ghost/65">
                            {t.facts.occurredAt(validDate)}
                          </time>
                        )}
                        {invalidDate && (
                          <span className="shrink-0 tabular-nums text-ghost/65">
                            {t.facts.invalidAt(invalidDate)}
                          </span>
                        )}
                        {createdDate && (
                          <time
                            dateTime={fact.created_at}
                            className="shrink-0 tabular-nums text-ghost/75"
                          >
                            {t.facts.createdAt(createdDate)}
                          </time>
                        )}
                      </div>
                    </div>
                  )
                  const isCollapsing = collapsingIds.includes(fact.fact_id)
                  return (
                    <li
                      key={fact.fact_id}
                      className="fact-list-item"
                      data-collapsing={isCollapsing ? 'true' : undefined}
                      aria-hidden={isCollapsing || undefined}
                    >
                      <div className="fact-collapse-inner">
                        <div className="group my-0.5 flex items-center gap-2 rounded-[10px] px-3 py-2.5 transition-colors hover:bg-selected/40">
                          {hasSources ? (
                            <button
                              type="button"
                              disabled={isCollapsing}
                              onClick={() => setSourceOf(fact)}
                              aria-label={t.facts.viewSource}
                              className="flex min-w-0 flex-1 cursor-pointer items-center rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-brand-cyan"
                            >
                              {factContent}
                            </button>
                          ) : (
                            <div className="flex min-w-0 flex-1 items-center">
                              {factContent}
                            </div>
                          )}
                          <div className="flex shrink-0 items-center justify-end transition-opacity [@media(hover:hover)_and_(pointer:fine)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-has-[:focus-visible]:opacity-100">
                            <button
                              type="button"
                              disabled={isCollapsing}
                              onClick={() => setConfirmFact(fact)}
                              className="grid h-7 w-7 place-items-center rounded-lg text-ghost transition-colors hover:bg-selected hover:text-brand-rose focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                              aria-label={t.common.delete}
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </div>
                      </div>
                    </li>
                  )
                })}
              </ul>
              {hasMore && (
                <div className="flex justify-center border-t border-line/40 py-3">
                  <Button
                    variant="ghost"
                    className="h-8 rounded-[10px] px-3.5 py-0 text-xs"
                    loading={list.isFetchingNextPage}
                    disabled={list.isPlaceholderData || list.isFetching || Boolean(listError)}
                    onClick={() => { void list.fetchNextPage() }}
                  >
                    {t.facts.loadMore}
                  </Button>
                </div>
              )}
              </div>
            </div>
          ) : listError ? null : list.isPlaceholderData || !list.isSuccess ? <Spinner fullArea /> : (
            <PageEmptyState
              title={trimmedQuery || categories.length > 0 || state !== 'all' || !hideSensitive
                ? t.facts.noMatchTitle
                : t.facts.emptyTitle}
            />
          )}
        </div>
      </div>

      {/* 溯源（source_message_ids）：按消息标识独立读取原文 */}
      <Modal
        open={!!sourceOf}
        title={
          <span className="inline-flex items-center gap-2.5">
            <span>{t.facts.sourceTitle}</span>
            {sourceMessages.length > 0 && (
              <span className="rounded-full bg-ink-700 px-2.5 py-0.5 text-xs font-normal tabular-nums text-ghost">
                {t.facts.sourceCount(sourceMessages.length)}
              </span>
            )}
          </span>
        }
        onClose={() => setSourceOf(null)}
      >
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
              <ol className="flex flex-col gap-3.5 pt-1">
                {sourceMessages.map((message) => {
                  const isUser = message.role === 'user'
                  const stamp = formatDateTime(message.sent_at ?? message.created_at)
                  const shortStamp = stamp.length >= 16 ? stamp.slice(0, 16) : stamp
                  return (
                    <li
                      key={message.message_id}
                      className={`flex max-w-[86%] flex-col ${isUser ? 'self-end items-end' : 'self-start items-start'}`}
                    >
                      <div
                        className={`rounded-[18px] px-4 py-2.5 text-sm leading-[1.65] ${
                          isUser
                            ? 'rounded-br-[5px] border border-control-line/35 bg-selected'
                            : 'rounded-bl-[5px] border border-line/50 bg-ink-700/70'
                        }`}
                      >
                        <p className="whitespace-pre-wrap break-words text-foreground">
                          {message.content}
                        </p>
                      </div>
                      {shortStamp && (
                        <time
                          dateTime={message.sent_at ?? message.created_at}
                          className="mt-1.5 px-1.5 text-[11px] tabular-nums text-ghost/75"
                        >
                          {shortStamp}
                        </time>
                      )}
                    </li>
                  )
                })}
              </ol>
            ) : !sourceError && <p className="text-sm text-ghost">{t.facts.sourceMissing}</p>}
          </div>
        )}
      </Modal>

      {/* 删除 */}
      <ConfirmDialog
        open={!!confirmFact}
        title={t.facts.deleteTitle}
        danger
        minimal
        confirmLabel={t.facts.deleteConfirmLabel}
        loading={deleteFact.isPending}
        body={
          confirmFact && (
            <p className="rounded-[14px] bg-ink-700/75 px-4 py-3 text-[13.5px] leading-[1.6] text-foreground">
              {confirmFact.text}
            </p>
          )
        }
        onClose={() => setConfirmFact(null)}
        onConfirm={() => {
          if (!confirmFact) return
          const targetId = confirmFact.fact_id
          deleteFact.mutate(targetId, {
            onSuccess: () => {
              setConfirmFact(null)
              setCollapsingIds((prev) => (prev.includes(targetId) ? prev : [...prev, targetId]))
              toast.success(t.facts.deleted)
            },
            onError: (e) => toast.error(String((e as Error).message)),
          })
        }}
      />
    </div>
  )
}
