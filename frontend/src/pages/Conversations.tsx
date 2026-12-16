import { useId, useRef, useState } from 'react'
import { Maximize, Minimize, Search, X } from 'lucide-react'

import { PageEmptyState } from '../components/PageEmptyState'
import { Button, ErrorState, PageHeader, Spinner, cx } from '../components/ui'
import { useSessionMessages, useSessions } from '../hooks/queries'
import { useScrollFade } from '../hooks/useScrollFade'
import { copy as t } from '../lib/copy'
import { formatDateTime, splitStamp } from '../lib/format'

function shortTime(iso: string): string {
  const { time } = splitStamp(formatDateTime(iso))
  return time.length >= 5 ? time.slice(0, 5) : time
}

function groupSessionsByDate<T extends { session_id: string; created_at: string }>(
  items: T[],
): Array<{ date: string; sessions: T[] }> {
  const groups: Array<{ date: string; sessions: T[] }> = []
  const byDate = new Map<string, T[]>()
  for (const item of items) {
    const { date } = splitStamp(formatDateTime(item.created_at))
    const key = date || item.created_at
    let list = byDate.get(key)
    if (!list) {
      list = []
      byDate.set(key, list)
      groups.push({ date: key, sessions: list })
    }
    list.push(item)
  }
  return groups
}

export default function Conversations() {
  const sessions = useSessions()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(false)
  const [query, setQuery] = useState('')
  const searchInput = useRef<HTMLInputElement>(null)
  const detailsId = useId()
  const items = sessions.data?.pages.flatMap(page => page.items) ?? []
  const normalizedQuery = query.trim().toLowerCase()
  const filteredItems = normalizedQuery
    ? items.filter(item =>
      (item.preview ?? '').toLowerCase().includes(normalizedQuery)
      || item.session_id.toLowerCase().includes(normalizedQuery))
    : items
  const dateGroups = groupSessionsByDate(filteredItems)
  const listScrollRef = useScrollFade<HTMLDivElement>(`${filteredItems.length}:${normalizedQuery}`)
  const activeSessionId =
    selectedId && filteredItems.some(item => item.session_id === selectedId)
      ? selectedId
      : (filteredItems[0]?.session_id ?? null)

  return (
    <div className="flex h-full min-h-0 flex-1 flex-col gap-6">
      <PageHeader title={t.nav.conversations} />
      {sessions.isPending && <Spinner fullArea />}
      {sessions.isError && (
        <ErrorState
          message={sessions.isFetchNextPageError ? t.conversations.moreSessionsError : t.conversations.sessionsError}
          isRetrying={sessions.isFetching}
          onRetry={() => { void (sessions.isFetchNextPageError ? sessions.fetchNextPage() : sessions.refetch()) }}
        />
      )}
      {items.length > 0 && (
        <div
          data-expanded={expanded ? 'true' : 'false'}
          className="conversations-workspace min-h-0 flex-1"
        >
          <section
            aria-label={t.nav.conversations}
            aria-hidden={expanded || undefined}
            className="conversations-list-pane flex flex-col overflow-hidden rounded-[20px] border border-line/60 bg-ink-800/85 shadow-card"
          >
            <div className="shrink-0 border-b border-line/40 p-3">
              <div className="flex h-9 items-center gap-2 rounded-[12px] border border-line/65 bg-ink-700/75 px-3 transition-colors focus-within:border-control-line">
                <Search aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-ghost" />
                <input
                  ref={searchInput}
                  type="text"
                  value={query}
                  aria-label={t.conversations.searchPlaceholder}
                  className="h-full min-w-0 flex-1 bg-transparent text-[13px] text-foreground outline-none"
                  onChange={e => setQuery(e.target.value)}
                />
                {query.length > 0 && (
                  <button
                    type="button"
                    aria-label={t.conversations.clearSearch}
                    onClick={() => {
                      setQuery('')
                      searchInput.current?.focus()
                    }}
                    className="grid h-5 w-5 shrink-0 place-items-center rounded-full text-ghost transition-colors hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <X aria-hidden="true" className="h-3 w-3" />
                  </button>
                )}
              </div>
            </div>
            <div ref={listScrollRef} className="conversations-list-inner scroll-fade flex flex-1 flex-col gap-5 overflow-y-auto px-3 pb-5 pt-6">
              {dateGroups.length > 0 ? dateGroups.map(group => (
                <div key={group.date}>
                  <div className="px-3 pb-2 text-[11.5px] font-medium tabular-nums text-ghost/70">
                    {group.date}
                  </div>
                  <ul className="divide-y divide-line/40">
                    {group.sessions.map(session => {
                      const active = activeSessionId === session.session_id
                      const preview = session.preview?.trim()
                      const messageCount = session.message_count ?? 0
                      const factCount = session.fact_count ?? 0
                      const hasCounts = messageCount > 0 || factCount > 0
                      return (
                        <li key={session.session_id}>
                          <button
                            type="button"
                            aria-current={active ? 'true' : undefined}
                            aria-controls={active ? detailsId : undefined}
                            className={cx(
                              'my-0.5 flex w-full flex-col gap-2.5 rounded-[12px] px-3.5 py-3 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand-cyan',
                              active
                                ? 'bg-selected shadow-[inset_0_0_0_1px_rgb(var(--memory-control-border)/58%)]'
                                : 'hover:bg-selected/45',
                            )}
                            onClick={() => setSelectedId(session.session_id)}
                          >
                            <div className="flex items-start justify-between gap-2.5">
                              <span
                                className={cx(
                                  'line-clamp-2 min-w-0 flex-1 text-[13.5px] leading-[1.5]',
                                  preview
                                    ? 'font-medium text-foreground'
                                    : 'italic text-ghost/65',
                                )}
                              >
                                {preview || t.conversations.emptyPreview}
                              </span>
                              <time
                                dateTime={session.created_at}
                                className="shrink-0 pt-0.5 text-[11.5px] leading-[1.5] tabular-nums text-ghost/75"
                              >
                                {shortTime(session.created_at)}
                              </time>
                            </div>
                            {hasCounts && (
                              <div className="flex flex-wrap items-center gap-1.5">
                                {messageCount > 0 && (
                                  <span className="conversation-pill conversation-pill-msg">
                                    {t.conversations.messageCount(messageCount)}
                                  </span>
                                )}
                                {factCount > 0 && (
                                  <span className="conversation-pill conversation-pill-mem">
                                    {t.conversations.factCount(factCount)}
                                  </span>
                                )}
                              </div>
                            )}
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                </div>
              )) : (
                <div className="flex flex-1 items-center justify-center py-10 text-xs text-ghost/75">
                  {t.conversations.searchEmptyTitle}
                </div>
              )}
              {sessions.hasNextPage && !sessions.isFetchNextPageError && (
                <div className="flex justify-center pt-1">
                  <Button
                    type="button"
                    variant="ghost"
                    className="h-8 rounded-[10px] px-3.5 py-0 text-xs"
                    disabled={sessions.isFetching}
                    onClick={() => { void sessions.fetchNextPage() }}
                  >
                    {sessions.isFetchingNextPage ? t.conversations.loadingMore : t.conversations.loadMoreSessions}
                  </Button>
                </div>
              )}
            </div>
          </section>

          <section
            aria-label={t.conversations.messagesTitle}
            className="conversations-reader-pane flex flex-col overflow-hidden rounded-[20px] border border-line/60 bg-ink-800/85 shadow-card"
          >
            <button
              type="button"
              aria-label={expanded ? t.conversations.restoreReader : t.conversations.expandReader}
              aria-pressed={expanded}
              disabled={!activeSessionId && !expanded}
              className="absolute right-4 top-3.5 z-10 flex h-8 w-8 items-center justify-center rounded-[10px] border-0 bg-transparent text-ghost/75 transition-colors hover:bg-selected/60 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
              onClick={() => setExpanded(value => !value)}
            >
              {expanded
                ? <Minimize className="h-4 w-4" aria-hidden="true" />
                : <Maximize className="h-4 w-4" aria-hidden="true" />}
            </button>
            {activeSessionId ? (
              <SessionMessages id={detailsId} sessionId={activeSessionId} />
            ) : (
              <div role="status" className="grid flex-1 place-items-center text-sm text-ghost">
                {t.conversations.searchEmptyTitle}
              </div>
            )}
          </section>
        </div>
      )}
      {sessions.data && !sessions.isError && items.length === 0 && (
        <PageEmptyState title={t.conversations.sessionsEmptyTitle} />
      )}
    </div>
  )
}

function SessionMessages({ id, sessionId }: { id: string; sessionId: string }) {
  const messages = useSessionMessages(sessionId)
  const items = messages.data?.pages.flatMap(page => page.items) ?? []
  const readerScrollRef = useScrollFade<HTMLDivElement>(`${sessionId}:${items.length}`)

  return (
    <div id={id} className="flex min-h-0 flex-1 flex-col">
      <div ref={readerScrollRef} className="scroll-fade flex flex-1 flex-col gap-4 overflow-y-auto px-8 pb-9 pt-12">
        {messages.isPending && <Spinner />}
        {items.length > 0 && (
          <ol className="mx-auto flex w-full max-w-[920px] flex-col gap-4">
            {items.map(message => {
              const isUser = message.role === 'user'
              return (
                <li
                  key={message.message_id}
                  className={cx(
                    'flex max-w-[74%] flex-col',
                    isUser ? 'self-end items-end' : 'self-start items-start',
                  )}
                >
                  <div
                    className={cx(
                      'rounded-[18px] px-4 py-2.5 text-sm leading-[1.65]',
                      isUser
                        ? 'rounded-br-[5px] border border-control-line/35 bg-selected'
                        : 'rounded-bl-[5px] border border-line/50 bg-ink-700/70',
                    )}
                  >
                    <p className="whitespace-pre-wrap break-words text-foreground">{message.content}</p>
                  </div>
                  <time
                    dateTime={message.recorded_at}
                    className="mt-1.5 px-1.5 text-[11px] tabular-nums text-ghost/65"
                  >
                    {shortTime(message.recorded_at)}
                  </time>
                </li>
              )
            })}
          </ol>
        )}
        {messages.data && !messages.isError && items.length === 0 && (
          <div className="flex flex-1 items-center justify-center py-12">
            <p className="text-sm text-ghost/80">{t.conversations.messagesEmptyTitle}</p>
          </div>
        )}
        {messages.isError && (
          <ErrorState
            message={messages.isFetchNextPageError ? t.conversations.moreMessagesError : t.conversations.messagesError}
            isRetrying={messages.isFetching}
            onRetry={() => { void (messages.isFetchNextPageError ? messages.fetchNextPage() : messages.refetch()) }}
          />
        )}
        {messages.hasNextPage && !messages.isFetchNextPageError && (
          <div className="flex justify-center pt-2">
            <Button
              type="button"
              variant="ghost"
              className="h-8 rounded-[10px] px-3.5 py-0 text-xs"
              disabled={messages.isFetching}
              onClick={() => { void messages.fetchNextPage() }}
            >
              {messages.isFetchingNextPage ? t.conversations.loadingMore : t.conversations.loadMoreMessages}
            </Button>
          </div>
        )}
      </div>
    </div>
  )
}
