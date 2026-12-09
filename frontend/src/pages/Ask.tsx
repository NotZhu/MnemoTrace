import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import {
  AlertCircle,
  CalendarDays,
  ChevronRight,
  Copy,
  Loader2,
  Minus,
  Plus,
  Search,
  SlidersHorizontal,
  Sparkles,
  Square,
  X,
} from 'lucide-react'

import { Modal } from '../components/Modal'
import { toast } from '../components/Toast'
import { Button, EmptyState, ErrorState, PageHeader, Spinner } from '../components/ui'
import { useAnswerStream, useFactSources, useRecall } from '../hooks/queries'
import type {
  AnswerRequest,
  RecallEvidence,
  RecallResponse,
} from '../lib/api'
import { copyText } from '../lib/clipboard'
import { copy as t } from '../lib/copy'
import { formatDateTime } from '../lib/format'
import { useAuth } from '../store/auth'
import { useSpacePreference } from '../store/preferences'

type QueryMode = 'answer' | 'recall'

const DEFAULT_TOP_K = 10

function formatEvidenceForCopy(items: readonly RecallEvidence[]): string {
  return items
    .map((item, idx) => {
      const meta: string[] = []
      const valid = formatDateTime(item.valid_at)
      const invalid = formatDateTime(item.invalid_at)
      if (valid) meta.push(valid)
      if (invalid) meta.push(t.ask.invalidAt(invalid))
      if (item.relation?.predicate) meta.push(item.relation.predicate)
      return meta.length ? `[${idx + 1}] ${item.text}（${meta.join(' · ')}）` : `[${idx + 1}] ${item.text}`
    })
    .join('\n')
}

export default function Ask() {
  const spaceId = useAuth((s) => s.spaceId)
  const recall = useRecall()
  const answerStream = useAnswerStream()

  const [query, setQuery] = useState('')
  const queryInput = useRef<HTMLInputElement>(null)
  const [topK, setTopK] = useSpacePreference('ask', 'topK')
  const [hideSensitive, setHideSensitive] = useSpacePreference('ask', 'hideSensitive')
  const [generateAnswer, setGenerateAnswer] = useSpacePreference('ask', 'generateAnswer')
  const topKControl = useRef<HTMLDivElement>(null)

  const [asOf, setAsOf] = useState('')
  const [showSettings, setShowSettings] = useState(false)
  const [preferRecent, setPreferRecent] = useState(false)
  const [graphEnabled, setGraphEnabled] = useState(false)
  const settingsRoot = useRef<HTMLDivElement>(null)
  const settingsTrigger = useRef<HTMLButtonElement>(null)
  const settingsPanelId = useId()

  const [lastMode, setLastMode] = useState<QueryMode | null>(null)
  const [sourceOf, setSourceOf] = useState<RecallEvidence | null>(null)

  useEffect(() => {
    recall.reset()
    setLastMode(null)
    setSourceOf(null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [spaceId])

  useEffect(() => {
    if (!showSettings) return
    const dismiss = (event: PointerEvent) => {
      if (!settingsRoot.current?.contains(event.target as Node)) setShowSettings(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      setShowSettings(false)
      if (settingsRoot.current?.contains(document.activeElement)) {
        event.preventDefault()
        settingsTrigger.current?.focus()
      }
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [showSettings])

  useEffect(() => {
    if (!showSettings) return
    const control = topKControl.current
    if (!control) return
    const adjustTopK = (event: WheelEvent) => {
      if (event.ctrlKey || event.deltaY === 0) return
      event.preventDefault()
      setTopK((value) => Math.max(1, Math.min(100, value + (event.deltaY < 0 ? 1 : -1))))
    }
    // React 的 wheel 监听默认 passive；使用原生监听才能阻止页面跟着滚动。
    control.addEventListener('wheel', adjustTopK, { passive: false })
    return () => control.removeEventListener('wheel', adjustTopK)
  }, [setTopK, showSettings])

  const hasCustomSettings = (
    !generateAnswer
    || Boolean(asOf)
    || topK !== DEFAULT_TOP_K
    || !hideSensitive
    || preferRecent
    || graphEnabled
  )

  const resetSettings = () => {
    setGenerateAnswer(true)
    setAsOf('')
    setTopK(DEFAULT_TOP_K)
    setHideSensitive(true)
    setPreferRecent(false)
    setGraphEnabled(false)
  }

  const sourceQuery = useFactSources(sourceOf?.source_message_ids ?? [], Boolean(sourceOf))
  const sourceMessages = sourceQuery.data?.messages ?? []
  const failedSources = sourceQuery.data?.failedMessageIds.length ?? 0
  const sourceError = sourceQuery.error
    ? `来源读取失败：${sourceQuery.error.message}`
    : failedSources
      ? t.facts.sourceLoadFailed(failedSources)
      : null
  const sourcePredicate = sourceOf?.relation?.predicate

  const buildPayload = (q: string): AnswerRequest => ({
    query: q,
    top_k: topK,
    as_of: asOf ? new Date(`${asOf}T23:59:59`).toISOString() : undefined,
    include_sensitive: !hideSensitive,
    prefer_recent: preferRecent,
    graph: graphEnabled ? {} : undefined,
    track_usage: false,
  })

  const isStreamingAnswer = answerStream.phase === 'recalling' || answerStream.phase === 'streaming'
  const isBusy = isStreamingAnswer || recall.isPending

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (isBusy) return
    const q = query.trim()
    if (!q) return
    setSourceOf(null)
    const payload = buildPayload(q)
    if (generateAnswer) {
      recall.reset()
      setLastMode('answer')
      void answerStream.start(payload)
    } else {
      answerStream.reset()
      setLastMode('recall')
      recall.mutate(payload)
    }
  }

  const recallResult: RecallResponse | null =
    lastMode === 'answer' ? answerStream.evidence : lastMode === 'recall' ? (recall.data ?? null) : null
  const activeError: Error | null =
    lastMode === 'answer' ? answerStream.error : lastMode === 'recall' ? (recall.error as Error | null) : null
  const evidenceItems = recallResult?.evidence ?? []
  const showAnswerSection = lastMode === 'answer' && (
    answerStream.phase === 'streaming'
    || answerStream.phase === 'done'
    || answerStream.phase === 'stopped'
  )
  const isInitialState = !lastMode && !isBusy && !activeError

  return (
    <div className={`mx-auto flex w-full max-w-[880px] flex-1 flex-col ${isInitialState ? 'justify-center pb-20' : ''}`}>
      <PageHeader title={t.ask.title} />

      <div className="w-full">
        {isInitialState && (
          <div className="mb-6 flex items-center gap-2.5 sm:pl-[54px]">
            <h2 className="min-w-0 flex-1 text-center text-2xl font-medium tracking-[-0.025em] text-slate-100">
              {t.ask.welcomeTitle}
            </h2>
            <span aria-hidden="true" className="w-11 shrink-0" />
          </div>
        )}

        <form onSubmit={submit} className="relative flex items-center gap-2.5 sm:pl-[54px]">
        <div
          aria-busy={isBusy}
          className="flex h-14 min-w-0 flex-1 items-center gap-2.5 rounded-[22px] border border-field-line/75 bg-ink-800 pl-4 pr-2 shadow-card transition-[border-color,box-shadow] focus-within:border-brand-cyan focus-within:ring-2 focus-within:ring-brand-cyan/15"
        >
          {isBusy
            ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-ghost motion-reduce:animate-none" />
            : <Search className="h-4 w-4 shrink-0 text-ghost" />}
          <input
            ref={queryInput}
            aria-label={t.ask.placeholder}
            maxLength={4096}
            className="h-full min-w-0 w-full bg-transparent py-3 text-[15px] text-slate-100 outline-none placeholder:text-ghost/70"
            placeholder={t.ask.placeholder}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query.length > 0 && (
            <button
              type="button"
              aria-label={t.ask.clearQuery}
              title={t.ask.clearQuery}
              onClick={() => {
                setQuery('')
                queryInput.current?.focus()
              }}
              className="grid h-7 w-7 shrink-0 place-items-center rounded-full text-ghost transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
            >
              <X aria-hidden="true" className="h-3.5 w-3.5" />
            </button>
          )}
          {isStreamingAnswer ? (
            <Button
              type="button"
              variant="danger"
              onClick={answerStream.stop}
              className="h-10 shrink-0 rounded-[15px] px-4 py-0"
            >
              <Square className="h-3 w-3 fill-current" />
              {t.ask.stopBtn}
            </Button>
          ) : (
            <Button
              type="submit"
              loading={recall.isPending}
              disabled={!query.trim()}
              className="h-10 shrink-0 rounded-[15px] px-4 py-0"
            >
              {!recall.isPending && (
                generateAnswer
                  ? <Sparkles className="h-3.5 w-3.5" />
                  : <Search className="h-3.5 w-3.5" />
              )}
              {generateAnswer ? t.ask.searchBtn : t.ask.recallOnlyBtn}
            </Button>
          )}
        </div>

        <div ref={settingsRoot} className="shrink-0">
          <button
            ref={settingsTrigger}
            type="button"
            aria-label={t.ask.settingsLabel}
            aria-controls={showSettings ? settingsPanelId : undefined}
            aria-expanded={showSettings}
            onClick={() => setShowSettings((v) => !v)}
            className={`relative grid h-11 w-11 place-items-center rounded-2xl transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan ${showSettings ? 'bg-selected text-foreground' : 'bg-transparent text-ghost hover:bg-secondary hover:text-foreground'}`}
          >
            <SlidersHorizontal aria-hidden="true" className="h-[18px] w-[18px]" />
            {hasCustomSettings && (
              <span aria-hidden="true" className="absolute right-2 top-2 h-1.5 w-1.5 rounded-full bg-brand-mint" />
            )}
          </button>

          {showSettings && (
            <div
              id={settingsPanelId}
              className="absolute right-0 top-full z-30 mt-2.5 w-[236px] max-w-[calc(100vw-2rem)] rounded-[20px] border border-line/70 bg-ink-800/95 p-4 text-sm text-foreground shadow-card backdrop-blur-md"
            >
              <div className="mb-3 flex h-6 items-center justify-between">
                <span className="text-xs font-medium text-ghost">{t.ask.settingsLabel}</span>
                {hasCustomSettings && (
                  <button
                    type="button"
                    onClick={resetSettings}
                    className="inline-flex h-6 items-center rounded-lg px-2 text-xs font-medium text-brand-cyan transition-colors hover:bg-secondary hover:text-foreground"
                  >
                    {t.ask.resetSettings}
                  </button>
                )}
              </div>

              <div className="space-y-2.5">
                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.generateAnswer}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={generateAnswer}
                    aria-label={t.ask.generateAnswer}
                    onClick={() => setGenerateAnswer((v) => !v)}
                    className="inline-flex items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <span aria-hidden="true" className="switch-track">
                      <span className="switch-thumb" />
                    </span>
                  </button>
                </div>

                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.asOfControlLabel}</span>
                  <div className="inline-flex h-7 w-[96px] items-center justify-center gap-0.5 rounded-[9px] border border-line/80 bg-ink-700/80 px-1.5 text-slate-100 transition-colors focus-within:border-control-line">
                    <div className="relative inline-flex h-full min-w-0 flex-1 items-center justify-center gap-1.5">
                      <input
                        id="ask-as-of"
                        className="ask-date-input peer absolute inset-0 h-full w-full cursor-pointer opacity-0"
                        aria-label={t.ask.asOfLabel}
                        type="date"
                        value={asOf}
                        onChange={(e) => setAsOf(e.target.value)}
                        onClick={(e) => e.currentTarget.showPicker?.()}
                      />
                      <span
                        aria-hidden="true"
                        className={`pointer-events-none whitespace-nowrap tabular-nums peer-focus-visible:underline peer-focus-visible:underline-offset-4 ${asOf ? 'text-[11px]' : 'text-xs'}`}
                      >
                        {asOf || t.ask.asOfAny}
                      </span>
                      {!asOf && (
                        <CalendarDays aria-hidden="true" className="pointer-events-none h-3 w-3 shrink-0 text-ghost peer-focus-visible:text-brand-cyan" />
                      )}
                    </div>
                    {asOf && (
                      <button
                        type="button"
                        aria-label={t.ask.clearAsOf}
                        title={t.ask.clearAsOf}
                        onClick={() => setAsOf('')}
                        className="grid h-3.5 w-3.5 shrink-0 place-items-center rounded-full text-ghost transition hover:bg-selected hover:text-foreground"
                      >
                        <X className="h-2.5 w-2.5" />
                      </button>
                    )}
                  </div>
                </div>

                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.topKControlLabel}</span>
                  <div
                    ref={topKControl}
                    title={t.ask.topKHint}
                    className="inline-flex h-7 w-[80px] cursor-ns-resize items-center justify-between rounded-[9px] border border-line/80 bg-ink-700/80 px-0.5"
                  >
                    <button
                      type="button"
                      aria-label={t.ask.decreaseTopK}
                      disabled={topK <= 1}
                      onClick={() => setTopK((v) => Math.max(1, v - 1))}
                      className="grid h-5 w-5 place-items-center rounded-md text-ghost transition hover:bg-selected hover:text-foreground disabled:opacity-40"
                    >
                      <Minus aria-hidden="true" className="h-3 w-3" />
                    </button>
                    <output
                      id="ask-top-k"
                      aria-label={t.ask.topKLabel}
                      className="inline-flex flex-1 items-center justify-center text-xs font-semibold tabular-nums text-slate-100"
                    >
                      {topK}
                    </output>
                    <button
                      type="button"
                      aria-label={t.ask.increaseTopK}
                      disabled={topK >= 100}
                      onClick={() => setTopK((v) => Math.min(100, v + 1))}
                      className="grid h-5 w-5 place-items-center rounded-md text-ghost transition hover:bg-selected hover:text-foreground disabled:opacity-40"
                    >
                      <Plus aria-hidden="true" className="h-3 w-3" />
                    </button>
                  </div>
                </div>

                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.hideSensitive}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={hideSensitive}
                    aria-label={t.ask.hideSensitive}
                    onClick={() => setHideSensitive((v) => !v)}
                    className="inline-flex items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <span aria-hidden="true" className="switch-track">
                      <span className="switch-thumb" />
                    </span>
                  </button>
                </div>

                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.preferRecent}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={preferRecent}
                    aria-label={t.ask.preferRecent}
                    onClick={() => setPreferRecent((v) => !v)}
                    className="inline-flex items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <span aria-hidden="true" className="switch-track">
                      <span className="switch-thumb" />
                    </span>
                  </button>
                </div>

                <div className="flex h-7 items-center justify-between gap-3">
                  <span className="text-[13.5px] text-slate-100">{t.ask.graphToggle}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={graphEnabled}
                    aria-label={t.ask.graphToggle}
                    onClick={() => setGraphEnabled((v) => !v)}
                    className="inline-flex items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <span aria-hidden="true" className="switch-track">
                      <span className="switch-thumb" />
                    </span>
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      </form>
      </div>

      {(answerStream.phase === 'recalling' || recall.isPending) && (
        <div className="mt-6 sm:px-[54px]">
          <Spinner label={t.ask.searching} delayMs={0} />
        </div>
      )}
      {activeError && (
        <div className="mt-6 sm:px-[54px]">
          <ErrorState message={activeError.message} />
        </div>
      )}

      {showAnswerSection && (
        <div className="mt-6 space-y-3 sm:px-[54px]">
          {answerStream.answerStatus === 'model_not_configured' && (
            <div className="flex items-center gap-2.5 rounded-2xl border border-line/60 bg-ink-800/85 px-4 py-3 text-[13px] text-ghost">
              <AlertCircle aria-hidden="true" className="h-4 w-4 shrink-0" />
              <span role="status">{t.ask.answerUnconfigured}</span>
            </div>
          )}
          {answerStream.answerStatus === 'model_failed' && (
            <div className="flex items-center gap-2.5 rounded-2xl border border-brand-rose/30 bg-brand-rose/[0.08] px-4 py-3 text-[13px] text-brand-rose">
              <AlertCircle aria-hidden="true" className="h-4 w-4 shrink-0" />
              <span role="status">{t.ask.answerFailed}</span>
            </div>
          )}
          {answerStream.answerStatus === 'empty' && (
            <div className="flex items-center gap-2.5 rounded-2xl border border-line/60 bg-ink-800/85 px-4 py-3 text-[13px] text-ghost">
              <AlertCircle aria-hidden="true" className="h-4 w-4 shrink-0" />
              <span role="status">{t.ask.answerEmpty}</span>
            </div>
          )}
          {(answerStream.answer || answerStream.phase === 'streaming') && (
            <section className="rounded-[22px] border border-line/60 bg-ink-800/90 px-6 py-5 shadow-card">
              <div className="mb-3 flex items-center justify-between gap-2">
                <div className="inline-flex items-center gap-2 text-[12.5px] font-medium text-ghost">
                  <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-brand-mint" />
                  <span>{answerStream.phase === 'streaming' ? t.ask.generating : t.ask.answer}</span>
                </div>
                {answerStream.answer && answerStream.phase !== 'streaming' && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        await copyText(answerStream.answer)
                        toast.success(t.common.copied)
                      } catch {
                        toast.error(t.common.copyFailed)
                      }
                    }}
                    className="inline-flex h-7 items-center gap-1.5 rounded-lg px-2 text-xs font-medium text-ghost transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                  >
                    <Copy aria-hidden="true" className="h-3.5 w-3.5" />
                    <span>{t.ask.copyAnswer}</span>
                  </button>
                )}
              </div>
              <p className="whitespace-pre-wrap text-[15.5px] leading-[1.82] tracking-[-0.005em] text-slate-100">
                {answerStream.answer}
                {answerStream.phase === 'streaming' && (
                  <span aria-hidden="true" className="ml-1.5 inline-block h-[7px] w-[7px] animate-pulse rounded-full bg-brand-mint align-middle" />
                )}
              </p>
              {(answerStream.phase === 'stopped' || evidenceItems.length > 0) && (
                <div className="mt-4 flex items-center justify-between gap-2 border-t border-line/40 pt-3 text-xs text-ghost/85">
                  {answerStream.phase === 'stopped' ? (
                    <span role="status">{t.ask.answerStopped}</span>
                  ) : (
                    <span>{t.ask.basedOnEvidence(evidenceItems.length)}</span>
                  )}
                </div>
              )}
            </section>
          )}
        </div>
      )}

      {recallResult && (
        evidenceItems.length > 0 ? (
          <section className="mt-7 sm:px-[54px]">
            <div className="flex flex-wrap items-center justify-between gap-2 px-2 pb-2">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px]">
                <span className="font-medium tabular-nums text-ghost">
                  {t.ask.evidenceSectionTitle(evidenceItems.length)}
                </span>
                {recallResult.truncated && (
                  <span className="inline-flex items-center gap-1 text-xs text-brand-amber">
                    {t.ask.truncatedBadge}
                  </span>
                )}
                {recallResult.degraded_reason && (
                  <span className="inline-flex items-center gap-1 text-xs text-brand-amber">
                    <AlertCircle aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
                    {recallResult.degraded_reason === 'embedding_timeout'
                      ? t.ask.degradedEmbedding
                      : t.ask.degradedReranker}
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={async () => {
                  try {
                    await copyText(formatEvidenceForCopy(evidenceItems))
                    toast.success(t.common.copied)
                  } catch {
                    toast.error(t.common.copyFailed)
                  }
                }}
                className="inline-flex h-7 items-center gap-1.5 rounded-lg px-2 text-xs font-medium text-ghost transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
              >
                <Copy aria-hidden="true" className="h-3.5 w-3.5" />
                <span>{t.ask.copyEvidence}</span>
              </button>
            </div>

            <ol className="overflow-hidden rounded-[20px] border border-line/60 bg-ink-800/85 shadow-card">
              {evidenceItems.map((item, idx) => {
                const validAt = formatDateTime(item.valid_at)
                const invalidAt = formatDateTime(item.invalid_at)
                const hasSources = item.source_message_ids.length > 0
                const rowBody = (
                  <>
                    <div className="min-w-0 flex-1 break-words">
                      <p className="text-sm leading-relaxed text-slate-100">{item.text}</p>
                      {(validAt || invalidAt || item.relation?.predicate) && (
                        <div className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-ghost/85">
                          {validAt && <time className="tabular-nums">{validAt}</time>}
                          {invalidAt && <time className="tabular-nums">· {t.ask.invalidAt(invalidAt)}</time>}
                          {item.relation?.predicate && (
                            <span className="font-mono text-[11.5px] text-ghost/75">
                              {item.relation.predicate}
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                    {hasSources && (
                      <ChevronRight
                        aria-hidden="true"
                        className="h-4 w-4 shrink-0 text-ghost/60 transition-all group-hover:translate-x-0.5 group-hover:text-foreground"
                      />
                    )}
                  </>
                )

                return (
                  <li
                    key={item.fact_id}
                    className={
                      idx > 0
                        ? 'relative before:pointer-events-none before:absolute before:inset-x-[18px] before:top-0 before:h-px before:bg-line/45'
                        : 'relative'
                    }
                  >
                    {hasSources ? (
                      <button
                        type="button"
                        onClick={() => setSourceOf(item)}
                        aria-label={`${t.facts.viewSource}：${item.text}`}
                        className="group flex w-full items-center gap-4 px-[18px] py-3.5 text-left transition-colors hover:bg-ink-700/55 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-cyan"
                      >
                        {rowBody}
                      </button>
                    ) : (
                      <div className="flex items-center gap-4 px-[18px] py-3.5">
                        {rowBody}
                      </div>
                    )}
                  </li>
                )
              })}
            </ol>
          </section>
        ) : (
          <div className="mt-8 sm:px-[54px]">
            <EmptyState
              title={t.ask.emptyTitle}
              hint={t.ask.emptyHint}
              icon={<Sparkles className="h-6 w-6" />}
            />
          </div>
        )
      )}

      <Modal
        open={!!sourceOf}
        placement="drawer"
        title={t.facts.sourceTitle}
        onClose={() => setSourceOf(null)}
      >
        {sourceOf && (
          <div className="space-y-4">
            <div className="rounded-[14px] bg-ink-700/60 px-3.5 py-3">
              <div className="mb-1 flex items-center gap-2 text-[11px] text-ghost">
                <span>{t.ask.sourceFactLabel}</span>
                {sourcePredicate && (
                  <>
                    <span aria-hidden="true">·</span>
                    <span
                      title={`${t.facts.relationLabel}：${sourcePredicate}`}
                      aria-label={`${t.facts.relationLabel}：${sourcePredicate}`}
                      className="font-mono"
                    >
                      {sourcePredicate}
                    </span>
                  </>
                )}
              </div>
              <p className="break-words text-[13px] leading-relaxed text-slate-100">
                {sourceOf.text}
              </p>
            </div>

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
                        {t.conversations.roles[message.role]}
                      </span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <time className="shrink-0 tabular-nums">
                          {formatDateTime(message.event_time ?? message.recorded_at)}
                        </time>
                        <span aria-hidden="true">·</span>
                        <span
                          aria-label={`${t.facts.sessionLabel}：${message.session_id}`}
                          className="font-mono text-[11px] text-ghost/85"
                        >
                          {message.session_id}
                        </span>
                      </div>
                    </div>
                    <p className="whitespace-pre-wrap break-words text-[13.5px] leading-[1.68] text-slate-100">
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
