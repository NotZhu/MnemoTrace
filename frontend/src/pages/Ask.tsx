import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import {
  AlertCircle,
  ArrowUp,
  ChevronDown,
  ChevronRight,
  Loader2,
} from 'lucide-react'

import { Modal } from '../components/Modal'
import { ErrorState, PageHeader, Spinner } from '../components/ui'
import { useAnswerStream, useFactSources, useRecall } from '../hooks/queries'
import type {
  AnswerRequest,
  AnswerStatus,
  RecallEvidence,
  RecallResponse,
} from '../lib/api'
import { copy as t } from '../lib/copy'
import { formatDateTime, formatSourceLoadError } from '../lib/format'
import { useAuth } from '../store/auth'
import { useSpacePreference } from '../store/preferences'

type QueryMode = 'answer' | 'recall'

interface CompletedTurn {
  id: string
  question: string
  mode: QueryMode
  answer: string
  answerStatus: AnswerStatus | null
  stopped: boolean
  recallResult: RecallResponse | null
  errorMessage: string | null
}

const SCROLL_BOTTOM_THRESHOLD_PX = 48

export default function Ask() {
  const spaceId = useAuth((s) => s.spaceId)
  const recall = useRecall()
  const answerStream = useAnswerStream()

  const [query, setQuery] = useState('')
  const queryInput = useRef<HTMLTextAreaElement>(null)
  const scrollContainer = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)
  const [topK] = useSpacePreference('ask', 'topK')
  const [sourceTopK] = useSpacePreference('ask', 'sourceTopK')
  const [asOf] = useSpacePreference('ask', 'asOf')
  const [hideSensitive] = useSpacePreference('ask', 'hideSensitive')
  const [generateAnswer] = useSpacePreference('ask', 'generateAnswer')
  const [preferRecent] = useSpacePreference('ask', 'preferRecent')
  const [graphEnabled] = useSpacePreference('ask', 'graphEnabled')

  const [history, setHistory] = useState<CompletedTurn[]>([])
  const [activeTurn, setActiveTurn] = useState<{ id: string; question: string; mode: QueryMode } | null>(null)
  const [expandedRefs, setExpandedRefs] = useState<Record<string, boolean>>({})
  const [expandedSources, setExpandedSources] = useState<Record<string, boolean>>({})
  const [sourceOf, setSourceOf] = useState<RecallEvidence | null>(null)

  useEffect(() => {
    recall.reset()
    answerStream.reset()
    setHistory([])
    setActiveTurn(null)
    setExpandedRefs({})
    setExpandedSources({})
    setSourceOf(null)
    stickToBottom.current = true
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [spaceId])

  const sourceQuery = useFactSources(sourceOf?.source_message_ids ?? [], Boolean(sourceOf))
  const sourceMessages = sourceQuery.data?.messages ?? []
  const failedSources = sourceQuery.data?.failedMessageIds.length ?? 0
  const sourceError = formatSourceLoadError(sourceQuery.error, failedSources, t.facts.sourceLoadFailed)

  const buildPayload = (q: string): AnswerRequest => ({
    query: q,
    top_k: topK,
    as_of: asOf ? new Date(`${asOf}T23:59:59`).toISOString() : undefined,
    include_sensitive: !hideSensitive,
    prefer_recent: preferRecent,
    graph: graphEnabled ? {} : undefined,
    include_source_messages: sourceTopK > 0 ? true : undefined,
    source_top_k: sourceTopK > 0 ? sourceTopK : undefined,
    track_usage: false,
  })

  const isStreamingAnswer = answerStream.phase === 'recalling' || answerStream.phase === 'streaming'
  const isBusy = isStreamingAnswer || recall.isPending

  const activeRecallResult: RecallResponse | null =
    activeTurn?.mode === 'answer'
      ? answerStream.evidence
      : activeTurn?.mode === 'recall'
        ? (recall.data ?? null)
        : null
  const activeError: Error | null =
    activeTurn?.mode === 'answer'
      ? answerStream.error
      : activeTurn?.mode === 'recall'
        ? (recall.error as Error | null)
        : null

  const resizeTextarea = (el: HTMLTextAreaElement | null) => {
    if (!el?.style) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(150, el.scrollHeight)}px`
  }

  const handleThreadScroll = () => {
    const container = scrollContainer.current
    if (!container) return
    const distanceToBottom = container.scrollHeight - container.scrollTop - container.clientHeight
    stickToBottom.current = distanceToBottom <= SCROLL_BOTTOM_THRESHOLD_PX
  }

  useEffect(() => {
    const container = scrollContainer.current
    if (!container || !stickToBottom.current) return
    container.scrollTop = container.scrollHeight
  }, [history.length, activeTurn?.id, answerStream.answer, activeRecallResult])

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (isBusy) return
    const q = query.trim()
    if (!q) return

    // 将上一轮已完成的问答归档到对话历史中，保留多轮连续体验。
    if (activeTurn) {
      const snapshot: CompletedTurn = {
        id: activeTurn.id,
        question: activeTurn.question,
        mode: activeTurn.mode,
        answer: activeTurn.mode === 'answer' ? answerStream.answer : '',
        answerStatus: activeTurn.mode === 'answer' ? answerStream.answerStatus : null,
        stopped: activeTurn.mode === 'answer' && answerStream.phase === 'stopped',
        recallResult: activeRecallResult,
        errorMessage: activeError?.message ?? null,
      }
      setHistory((prev) => [...prev, snapshot])
    }

    setSourceOf(null)
    setQuery('')
    stickToBottom.current = true
    if (queryInput.current) queryInput.current.style.height = 'auto'

    const payload = buildPayload(q)
    const nextId = `turn-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
    if (generateAnswer) {
      recall.reset()
      setActiveTurn({ id: nextId, question: q, mode: 'answer' })
      void answerStream.start(payload)
    } else {
      answerStream.reset()
      setActiveTurn({ id: nextId, question: q, mode: 'recall' })
      recall.mutate(payload)
    }
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      if (!isBusy && query.trim()) {
        e.currentTarget.form?.requestSubmit()
      }
    }
  }

  const isInitialState = history.length === 0 && !activeTurn

  const composerForm = (
    <form onSubmit={submit} className="ask-composer-form">
      <div aria-busy={isBusy} className="ask-composer">
        <textarea
          ref={queryInput}
          rows={1}
          aria-label={t.ask.placeholder}
          maxLength={4096}
          className="ask-composer-input"
          placeholder={t.ask.placeholder}
          value={query}
          onKeyDown={handleKeyDown}
          onChange={(e) => {
            setQuery(e.target.value)
            resizeTextarea(e.target)
          }}
        />
        {isStreamingAnswer ? (
          <button
            type="button"
            onClick={answerStream.stop}
            aria-label={t.ask.stopBtn}
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-secondary text-foreground transition hover:bg-secondary-hover active:scale-95 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="h-3.5 w-3.5 rounded-[3px] bg-current" />
          </button>
        ) : (
          <button
            type="submit"
            disabled={!query.trim() || recall.isPending}
            aria-label={generateAnswer ? t.ask.searchBtn : t.ask.recallOnlyBtn}
            className={`grid h-9 w-9 shrink-0 place-items-center rounded-full transition active:scale-95 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan ${
              query.trim()
                ? 'bg-action-hover text-foreground hover:brightness-110'
                : 'cursor-not-allowed bg-ink-700/80 text-ghost/55'
            }`}
          >
            {recall.isPending
              ? <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin motion-reduce:animate-none" />
              : <ArrowUp aria-hidden="true" className="h-4 w-4 stroke-[2.2]" />}
          </button>
        )}
      </div>
    </form>
  )

  return (
    <div className="ask-chat-page">
      <PageHeader title={t.ask.title} />

      {isInitialState ? (
        <div className="flex flex-1 flex-col items-center justify-center px-1 pb-16">
          <h2 className="mb-6 text-center text-2xl font-medium tracking-[-0.025em] text-foreground">
            {t.ask.welcomeTitle}
          </h2>
          {composerForm}
        </div>
      ) : (
        <>
          <div ref={scrollContainer} onScroll={handleThreadScroll} className="ask-thread-scroll">
            <div className="ask-thread">
              {history.map((turn) => (
                <AskTurn
                  key={turn.id}
                  turn={{ ...turn, streaming: false, loading: false }}
                  refOpen={expandedRefs[turn.id]}
                  srcOpen={expandedSources[turn.id]}
                  onToggleRef={(next) => setExpandedRefs((prev) => ({ ...prev, [turn.id]: next }))}
                  onToggleSrc={(next) => setExpandedSources((prev) => ({ ...prev, [turn.id]: next }))}
                  onSelectSource={setSourceOf}
                />
              ))}
              {activeTurn && (
                <AskTurn
                  key={activeTurn.id}
                  turn={{
                    id: activeTurn.id,
                    question: activeTurn.question,
                    mode: activeTurn.mode,
                    answer: activeTurn.mode === 'answer' ? answerStream.answer : '',
                    answerStatus: activeTurn.mode === 'answer' ? answerStream.answerStatus : null,
                    streaming: activeTurn.mode === 'answer' && answerStream.phase === 'streaming',
                    loading:
                      (activeTurn.mode === 'answer' && answerStream.phase === 'recalling')
                      || (activeTurn.mode === 'recall' && recall.isPending),
                    stopped: activeTurn.mode === 'answer' && answerStream.phase === 'stopped',
                    recallResult: activeRecallResult,
                    errorMessage: activeError?.message ?? null,
                  }}
                  refOpen={expandedRefs[activeTurn.id]}
                  srcOpen={expandedSources[activeTurn.id]}
                  onToggleRef={(next) => setExpandedRefs((prev) => ({ ...prev, [activeTurn.id]: next }))}
                  onToggleSrc={(next) => setExpandedSources((prev) => ({ ...prev, [activeTurn.id]: next }))}
                  onSelectSource={setSourceOf}
                />
              )}
            </div>
          </div>

          <div className="ask-composer-wrap">
            {composerForm}
          </div>
        </>
      )}

      {/* 右侧记忆来源抽屉 */}
      <Modal
        open={!!sourceOf}
        placement="drawer"
        title={t.facts.sourceTitle}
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
              <div className="space-y-2.5">
                <p className="text-xs text-ghost">{t.facts.sourceFrom(sourceMessages.length)}</p>
                {sourceMessages.map((message) => (
                  <div
                    key={message.message_id}
                    className={`rounded-2xl border px-3.5 py-3 ${message.role === 'user' ? 'border-control-line/35 bg-selected/50' : 'border-line/45 bg-ink-700/45'}`}
                  >
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-ghost">
                      <span className="font-semibold text-foreground">
                        {t.ask.messageRoles[message.role]}
                      </span>
                      <time className="shrink-0 tabular-nums">
                        {formatDateTime(message.sent_at ?? message.created_at)}
                      </time>
                    </div>
                    <p className="whitespace-pre-wrap break-words text-[13.5px] leading-[1.68] text-foreground">
                      {message.content}
                    </p>
                  </div>
                ))}
              </div>
            ) : !sourceError && <p className="text-sm text-ghost">{t.facts.sourceMissing}</p>}
          </div>
        )}
      </Modal>
    </div>
  )
}

interface AskTurnData {
  id: string
  question: string
  mode: QueryMode
  answer: string
  answerStatus: AnswerStatus | null
  streaming: boolean
  loading: boolean
  stopped: boolean
  recallResult: RecallResponse | null
  errorMessage: string | null
}

function AskTurn({
  turn,
  refOpen,
  srcOpen,
  onToggleRef,
  onToggleSrc,
  onSelectSource,
}: {
  turn: AskTurnData
  refOpen?: boolean
  srcOpen?: boolean
  onToggleRef: (next: boolean) => void
  onToggleSrc: (next: boolean) => void
  onSelectSource: (item: RecallEvidence) => void
}) {
  const evidenceItems = turn.recallResult?.evidence ?? []
  const sourceMsgItems = turn.recallResult?.source_messages ?? []
  const hasAnswerText = Boolean(turn.answer) || turn.streaming
  // 默认收起参考记忆保持气泡极简；仅检索模式或问答降级无正文时自动展开，方便直接阅读证据。
  const defaultRefOpen = turn.mode === 'recall' || (!hasAnswerText && evidenceItems.length > 0)
  const isRefOpen = refOpen ?? defaultRefOpen
  const isSrcOpen = srcOpen ?? false

  const noticeText =
    turn.answerStatus === 'model_not_configured'
      ? t.ask.answerUnconfigured
      : turn.answerStatus === 'model_failed'
        ? t.ask.answerFailed
        : turn.answerStatus === 'empty'
          ? t.ask.answerEmpty
          : turn.stopped
            ? t.ask.answerStopped
            : null

  const isEmptyRecall = !turn.loading && !turn.errorMessage && turn.recallResult && evidenceItems.length === 0 && !hasAnswerText

  return (
    <div className="flex flex-col gap-3.5">
      <div className="flex justify-end">
        <div className="ask-user-bubble">{turn.question}</div>
      </div>

      <div className="flex flex-col items-start">
        {turn.errorMessage ? (
          <div className="ask-error-bubble" role="alert">
            <AlertCircle aria-hidden="true" className="h-4 w-4 shrink-0" />
            <span>{turn.errorMessage}</span>
          </div>
        ) : turn.loading ? (
          <div className="ask-shimmer-loading" role="status" aria-live="polite">
            <span aria-hidden="true" className="ask-shimmer-dot" />
            <span className="ask-shimmer-text">{t.ask.searching}</span>
          </div>
        ) : isEmptyRecall ? (
          <div className="ask-empty-bubble" role="status">
            {t.ask.emptyTitle}
          </div>
        ) : (
          <section className="ask-ai-bubble">
            {noticeText && !turn.stopped && (
              <div
                className={`flex items-center gap-2 px-[18px] pt-3.5 text-[12.5px] ${
                  !hasAnswerText ? 'pb-3' : ''
                } ${
                  turn.answerStatus === 'model_failed' ? 'text-brand-rose' : 'text-ghost'
                }`}
              >
                <AlertCircle aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
                <span role="status">{noticeText}</span>
              </div>
            )}

            {hasAnswerText && (
              <p className="ask-ai-text">
                {turn.answer}
                {turn.streaming && (
                  <span aria-hidden="true" className="ask-stream-cursor" />
                )}
              </p>
            )}

            {turn.stopped && (
              <div className="px-[18px] pb-3 text-[11.5px] text-ghost/80" role="status">
                {t.ask.answerStopped}
              </div>
            )}

            {evidenceItems.length > 0 && (
              <div className={hasAnswerText || noticeText ? 'ask-ref-footer' : 'ask-ref-footer-solo'}>
                <button
                  type="button"
                  aria-expanded={isRefOpen}
                  onClick={() => onToggleRef(!isRefOpen)}
                  className="ask-ref-toggle"
                >
                  <span className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5">
                    <span className="tabular-nums">{t.ask.evidenceSectionTitle(evidenceItems.length)}</span>
                    {turn.recallResult?.truncated && (
                      <span className="text-[11px] text-brand-amber">{t.ask.truncatedBadge}</span>
                    )}
                    {turn.recallResult?.degraded_reason && (
                      <span className="inline-flex items-center gap-1 text-[11px] text-brand-amber">
                        <AlertCircle aria-hidden="true" className="h-3 w-3 shrink-0" />
                        {turn.recallResult.degraded_reason === 'embedding_timeout'
                          ? t.ask.degradedEmbedding
                          : t.ask.degradedReranker}
                      </span>
                    )}
                  </span>
                  <ChevronDown
                    aria-hidden="true"
                    className={`h-3.5 w-3.5 shrink-0 transition-transform duration-200 ${isRefOpen ? 'rotate-180' : ''}`}
                  />
                </button>

                {isRefOpen && (
                  <ol className="ask-ref-list">
                    {evidenceItems.map((item) => {
                      const validAt = formatDateTime(item.valid_at)
                      const invalidAt = formatDateTime(item.invalid_at)
                      const hasSources = item.source_message_ids.length > 0
                      const rowBody = (
                        <>
                          <div className="min-w-0 flex-1 break-words">
                            <p className="ask-ref-text text-[13px] leading-[1.62]">{item.text}</p>
                            {(validAt || invalidAt || item.relation?.predicate) && (
                              <div className="ask-ref-meta mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px]">
                                {validAt && <time className="tabular-nums">{validAt}</time>}
                                {invalidAt && <time className="tabular-nums">· {t.ask.invalidAt(invalidAt)}</time>}
                                {item.relation?.predicate && (
                                  <span className="font-mono text-[11px]">
                                    {item.relation.predicate}
                                  </span>
                                )}
                              </div>
                            )}
                          </div>
                          {hasSources && (
                            <ChevronRight
                              aria-hidden="true"
                              className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ghost/55 transition-transform group-hover:translate-x-0.5 group-hover:text-foreground"
                            />
                          )}
                        </>
                      )

                      return (
                        <li key={item.fact_id} className="ask-ref-row">
                          {hasSources ? (
                            <button
                              type="button"
                              onClick={() => onSelectSource(item)}
                              aria-label={`${t.facts.viewSource}：${item.text}`}
                              className="ask-ref-item group"
                            >
                              {rowBody}
                            </button>
                          ) : (
                            <div className="ask-ref-item">{rowBody}</div>
                          )}
                        </li>
                      )
                    })}
                  </ol>
                )}
              </div>
            )}

            {sourceMsgItems.length > 0 && (
              <div className="ask-ref-footer">
                <button
                  type="button"
                  aria-expanded={isSrcOpen}
                  onClick={() => onToggleSrc(!isSrcOpen)}
                  className="ask-ref-toggle"
                >
                  <span className="flex flex-wrap items-center gap-x-2">
                    <span className="tabular-nums">{t.ask.sourceSectionTitle(sourceMsgItems.length)}</span>
                    {turn.recallResult?.source_messages_truncated && (
                      <span className="text-[11px] text-brand-amber">{t.ask.truncatedBadge}</span>
                    )}
                  </span>
                  <ChevronDown
                    aria-hidden="true"
                    className={`h-3.5 w-3.5 shrink-0 transition-transform duration-200 ${isSrcOpen ? 'rotate-180' : ''}`}
                  />
                </button>

                {isSrcOpen && (
                  <ol className="flex flex-col gap-2.5 border-t border-line/40 px-[18px] py-3.5">
                    {sourceMsgItems.map((message) => {
                      const stamp = formatDateTime(message.sent_at ?? message.created_at)
                      return (
                        <li
                          key={message.message_id}
                          className="rounded-xl border border-line/45 bg-ink-800/75 px-3.5 py-2.5 text-xs leading-relaxed"
                        >
                          <div className="mb-1 flex items-center justify-between gap-2 text-[11px] text-ghost">
                            <span className="font-medium text-foreground">{t.ask.messageRoles[message.role]}</span>
                            {stamp && <time className="tabular-nums">{stamp}</time>}
                          </div>
                          <p className="ask-ref-text whitespace-pre-wrap break-words">{message.content}</p>
                        </li>
                      )
                    })}
                  </ol>
                )}
              </div>
            )}
          </section>
        )}
      </div>
    </div>
  )
}
