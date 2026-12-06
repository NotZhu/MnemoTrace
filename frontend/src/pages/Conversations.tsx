import { useId, useState } from 'react'

import { PageEmptyState } from '../components/PageEmptyState'
import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { useSessionMessages, useSessions } from '../hooks/queries'
import { copy as t } from '../lib/copy'
import { formatDateTime } from '../lib/format'

export default function Conversations() {
  const sessions = useSessions()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const detailsId = useId()
  const items = sessions.data?.pages.flatMap(page => page.items) ?? []

  return (
    <div className="space-y-6">
      <PageHeader title={t.nav.conversations} />
      {sessions.isPending && <Spinner label={t.conversations.sessionsLoading} />}
      {sessions.isError && (
        <ErrorState
          message={sessions.isFetchNextPageError ? t.conversations.moreSessionsError : t.conversations.sessionsError}
          isRetrying={sessions.isFetching}
          onRetry={() => { void (sessions.isFetchNextPageError ? sessions.fetchNextPage() : sessions.refetch()) }}
        />
      )}
      {items.length > 0 && (
        <ul className="divide-y divide-line overflow-hidden rounded-xl border border-line">
          {items.map(session => {
            const expanded = selectedId === session.session_id
            return (
              <li key={session.session_id}>
                <button
                  type="button"
                  aria-expanded={expanded}
                  aria-controls={expanded ? detailsId : undefined}
                  className="flex w-full flex-wrap items-center justify-between gap-x-4 gap-y-1 px-4 py-3 text-left text-sm transition-colors hover:bg-selected focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand-cyan aria-expanded:bg-selected"
                  onClick={() => setSelectedId(expanded ? null : session.session_id)}
                >
                  <span className="break-all font-mono">{session.session_id}</span>
                  <time dateTime={session.created_at} className="text-xs tabular-nums text-ghost">
                    {t.conversations.createdAt} {formatDateTime(session.created_at)}
                  </time>
                </button>
                {expanded && <SessionMessages id={detailsId} sessionId={session.session_id} />}
              </li>
            )
          })}
        </ul>
      )}
      {sessions.data && !sessions.isError && items.length === 0 && (
        <PageEmptyState title={t.conversations.sessionsEmptyTitle} />
      )}
      {sessions.hasNextPage && !sessions.isFetchNextPageError && (
        <div className="mt-4 flex justify-center">
          <Button type="button" variant="ghost" disabled={sessions.isFetching}
            onClick={() => { void sessions.fetchNextPage() }}>
            {sessions.isFetchingNextPage ? t.conversations.loadingMore : t.conversations.loadMoreSessions}
          </Button>
        </div>
      )}
    </div>
  )
}

function SessionMessages({ id, sessionId }: { id: string; sessionId: string }) {
  const messages = useSessionMessages(sessionId)
  const items = messages.data?.pages.flatMap(page => page.items) ?? []

  return (
    <section id={id} aria-labelledby={`${id}-title`} className="space-y-3 border-t border-line px-4 py-4">
      <h3 id={`${id}-title`} className="text-sm font-medium">{t.conversations.messagesTitle}</h3>
      {messages.isPending && <Spinner label={t.conversations.messagesLoading} />}
      {messages.isError && (
        <ErrorState
          message={messages.isFetchNextPageError ? t.conversations.moreMessagesError : t.conversations.messagesError}
          isRetrying={messages.isFetching}
          onRetry={() => { void (messages.isFetchNextPageError ? messages.fetchNextPage() : messages.refetch()) }}
        />
      )}
      {items.length > 0 && (
        <ol className="space-y-2">
          {items.map(message => (
            <li key={message.message_id} className="rounded-lg border border-line bg-ink-700/40 p-3">
              <div className="mb-1 flex flex-wrap items-center gap-x-3 text-xs text-ghost">
                <span>{t.conversations.roles[message.role]}</span>
                <time dateTime={message.recorded_at} className="tabular-nums">{formatDateTime(message.recorded_at)}</time>
              </div>
              <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">{message.content}</p>
            </li>
          ))}
        </ol>
      )}
      {messages.data && !messages.isError && items.length === 0 && (
        <p className="text-sm text-ghost">{t.conversations.messagesEmptyTitle}</p>
      )}
      {messages.hasNextPage && !messages.isFetchNextPageError && (
        <Button type="button" variant="ghost" disabled={messages.isFetching}
          onClick={() => { void messages.fetchNextPage() }}>
          {messages.isFetchingNextPage ? t.conversations.loadingMore : t.conversations.loadMoreMessages}
        </Button>
      )}
    </section>
  )
}
