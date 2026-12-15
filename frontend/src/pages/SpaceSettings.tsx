import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Copy, Eraser, Minus, Plus, Save, Trash2, X } from 'lucide-react'

import { Button, Card, CardTitle, ErrorState, PageHeader, Spinner } from '../components/ui'
import { ConfirmDialog } from '../components/Modal'
import { SpacePicker } from '../components/SpacePicker'
import { toast } from '../components/Toast'
import {
  useCurrentSpace,
  useDeleteSpace,
  usePurgeSpace,
  useUpdateSpace,
} from '../hooks/queries'
import { newMessageId, type SpacePatch } from '../lib/api'
import { copyText } from '../lib/clipboard'
import { copy as t } from '../lib/copy'
import { formatDateTime } from '../lib/format'
import { DEFAULT_SPACE_PREFERENCES, useSpacePreference } from '../store/preferences'

export default function SpaceSettings() {
  const spaceQuery = useCurrentSpace()
  const updateSpace = useUpdateSpace()
  const purgeSpace = usePurgeSpace()
  const deleteSpace = useDeleteSpace()

  const nameInputId = useId()
  const [name, setName] = useState('')
  const [memoryDecay, setMemoryDecay] = useState(false)
  const [profileAutoRefresh, setProfileAutoRefresh] = useState(false)
  const [sessionSummaryEnabled, setSessionSummaryEnabled] = useState(false)
  const [dirty, setDirty] = useState(false)
  const syncedSpaceId = useRef<string | null>(null)

  const [purgeOpen, setPurgeOpen] = useState(false)
  const [purgeConfirmText, setPurgeConfirmText] = useState('')
  const purgeKeyRef = useRef<string | null>(null)

  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleteConfirmText, setDeleteConfirmText] = useState('')

  const space = spaceQuery.data

  useEffect(() => {
    if (!space) return
    const spaceSwitched = syncedSpaceId.current !== space.space_id
    if (spaceSwitched || !dirty) {
      syncedSpaceId.current = space.space_id
      setName(space.name)
      setMemoryDecay(space.memory_decay)
      setProfileAutoRefresh(space.profile_auto_refresh)
      setSessionSummaryEnabled(space.session_summary_enabled)
      if (spaceSwitched) setDirty(false)
    }
  }, [space, dirty])

  if (!space && spaceQuery.isLoading) {
    return (
      <div className="flex flex-1 flex-col gap-6">
        <PageHeader title={t.spaceSettings.title} />
        <Spinner fullArea />
      </div>
    )
  }
  if (!space) {
    return spaceQuery.isError ? (
      <div className="flex flex-1 flex-col gap-6">
        <PageHeader title={t.spaceSettings.title} />
        <ErrorState
          message={(spaceQuery.error as Error).message}
          isRetrying={spaceQuery.isFetching}
          onRetry={() => { void spaceQuery.refetch() }}
        />
      </div>
    ) : null
  }

  const trimmedName = name.trim()
  const patch: SpacePatch = {}
  if (trimmedName && trimmedName !== space.name) patch.name = trimmedName
  if (memoryDecay !== space.memory_decay) patch.memory_decay = memoryDecay
  if (profileAutoRefresh !== space.profile_auto_refresh) patch.profile_auto_refresh = profileAutoRefresh
  if (sessionSummaryEnabled !== space.session_summary_enabled) patch.session_summary_enabled = sessionSummaryEnabled
  const hasChanges = Object.keys(patch).length > 0

  const onSave = (event: FormEvent) => {
    event.preventDefault()
    if (!trimmedName) {
      toast.error(t.spaceSettings.nameRequired)
      return
    }
    if (!hasChanges) {
      setDirty(false)
      return
    }
    updateSpace.mutate(patch, {
      onSuccess: (updated) => {
        setName(updated.name)
        setMemoryDecay(updated.memory_decay)
        setProfileAutoRefresh(updated.profile_auto_refresh)
        setSessionSummaryEnabled(updated.session_summary_enabled)
        setDirty(false)
        toast.success(t.spaceSettings.saved)
      },
      onError: (error) => toast.error(String((error as Error).message)),
    })
  }

  const copySpaceId = async () => {
    try {
      await copyText(space.space_id)
      toast.success(t.spaceSettings.spaceIdCopied)
    } catch {
      toast.error(t.common.copyFailed)
    }
  }

  const openPurgeDialog = () => {
    purgeKeyRef.current = newMessageId()
    setPurgeConfirmText('')
    setPurgeOpen(true)
  }

  const closePurgeDialog = () => {
    if (purgeSpace.isPending) return
    purgeKeyRef.current = null
    setPurgeConfirmText('')
    setPurgeOpen(false)
  }

  const confirmPurge = () => {
    if (purgeConfirmText !== space.name) return
    const idempotencyKey = purgeKeyRef.current ?? newMessageId()
    purgeKeyRef.current = idempotencyKey
    purgeSpace.mutate(idempotencyKey, {
      onSuccess: () => {
        purgeKeyRef.current = null
        setPurgeConfirmText('')
        setPurgeOpen(false)
        toast.success(t.spaceSettings.purged)
      },
      onError: (error) => toast.error(String((error as Error).message)),
    })
  }

  const closeDeleteDialog = () => {
    if (deleteSpace.isPending) return
    setDeleteConfirmText('')
    setDeleteOpen(false)
  }

  const confirmDelete = () => {
    if (deleteConfirmText !== space.name) return
    deleteSpace.mutate(undefined, {
      onSuccess: () => {
        setDeleteConfirmText('')
        setDeleteOpen(false)
        toast.success(t.spaceSettings.deleted)
      },
      onError: (error) => toast.error(String((error as Error).message)),
    })
  }

  return (
    <div className="space-y-6">
      {spaceQuery.isError && (
        <ErrorState
          message={(spaceQuery.error as Error).message}
          isRetrying={spaceQuery.isFetching}
          onRetry={() => { void spaceQuery.refetch() }}
        />
      )}

      <PageHeader title={t.spaceSettings.title} />

      <Card>
        <CardTitle>记忆空间</CardTitle>
        <SpacePicker />
      </Card>

      <Card>
        <CardTitle>{t.spaceSettings.infoTitle}</CardTitle>

        <div className="mb-6 flex flex-wrap items-center gap-x-6 gap-y-2 rounded-xl border border-line/75 bg-ink-700/40 px-4 py-3 text-xs text-ghost">
          <div className="flex min-w-0 items-center gap-2">
            <span className="shrink-0">{t.spaceSettings.spaceIdLabel}：</span>
            <code className="break-all text-slate-200">{space.space_id}</code>
            <button
              type="button"
              onClick={copySpaceId}
              aria-label={t.spaceSettings.copySpaceId}
              title={t.spaceSettings.copySpaceId}
              className="rounded-md p-1 text-ghost transition hover:bg-selected hover:text-slate-100"
            >
              <Copy className="h-3.5 w-3.5" />
            </button>
          </div>
          <div>
            {t.spaceSettings.createdAtLabel}：{formatDateTime(space.created_at)}
          </div>
        </div>

        <form onSubmit={onSave} className="space-y-6">
          <div>
            <label htmlFor={nameInputId} className="label">
              {t.spaceSettings.nameLabel}
            </label>
            <input
              id={nameInputId}
              className="input mt-1.5 max-w-md"
              required
              maxLength={128}
              value={name}
              disabled={updateSpace.isPending}
              onChange={(event) => {
                setDirty(true)
                setName(event.target.value)
              }}
            />
          </div>

          <div className="space-y-3">
            <h4 className="text-xs font-medium tracking-wide text-ghost">{t.spaceSettings.policiesTitle}</h4>
            <div className="divide-y divide-line/60 rounded-xl border border-line/75 bg-ink-700/30 px-4">
              <PolicySwitchRow
                label={t.spaceSettings.memoryDecayLabel}
                hint={t.spaceSettings.memoryDecayHint}
                checked={memoryDecay}
                disabled={updateSpace.isPending}
                onChange={(next) => {
                  setDirty(true)
                  setMemoryDecay(next)
                }}
              />
              <PolicySwitchRow
                label={t.spaceSettings.profileAutoRefreshLabel}
                hint={t.spaceSettings.profileAutoRefreshHint}
                checked={profileAutoRefresh}
                disabled={updateSpace.isPending}
                onChange={(next) => {
                  setDirty(true)
                  setProfileAutoRefresh(next)
                }}
              />
              <PolicySwitchRow
                label={t.spaceSettings.sessionSummaryLabel}
                hint={t.spaceSettings.sessionSummaryHint}
                checked={sessionSummaryEnabled}
                disabled={updateSpace.isPending}
                onChange={(next) => {
                  setDirty(true)
                  setSessionSummaryEnabled(next)
                }}
              />
            </div>
          </div>

          <div className="flex justify-end">
            <Button
              type="submit"
              loading={updateSpace.isPending}
              disabled={!hasChanges || !trimmedName}
            >
              <Save className="h-4 w-4" /> {t.spaceSettings.save}
            </Button>
          </div>
        </form>
      </Card>

      <RetrievalSettingsCard />

      <Card className="border-brand-rose/25">
        <CardTitle>{t.spaceSettings.dangerTitle}</CardTitle>
        <div className="divide-y divide-line/60">
          <div className="flex flex-wrap items-center justify-between gap-4 pb-5">
            <div className="max-w-xl space-y-1">
              <div className="text-sm font-medium text-slate-100">{t.spaceSettings.purgeTitle}</div>
              <p className="text-xs leading-relaxed text-ghost">{t.spaceSettings.purgeDesc}</p>
            </div>
            <Button type="button" variant="danger" onClick={openPurgeDialog}>
              <Eraser className="h-4 w-4" /> {t.spaceSettings.purgeBtn}
            </Button>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 pt-5">
            <div className="max-w-xl space-y-1">
              <div className="text-sm font-medium text-slate-100">{t.spaceSettings.deleteTitle}</div>
              <p className="text-xs leading-relaxed text-ghost">{t.spaceSettings.deleteDesc}</p>
            </div>
            <Button
              type="button"
              variant="danger"
              onClick={() => {
                setDeleteConfirmText('')
                setDeleteOpen(true)
              }}
            >
              <Trash2 className="h-4 w-4" /> {t.spaceSettings.deleteBtn}
            </Button>
          </div>
        </div>
      </Card>

      <ConfirmDialog
        open={purgeOpen}
        onClose={closePurgeDialog}
        onConfirm={confirmPurge}
        title={t.spaceSettings.purgeConfirmTitle(space.name)}
        danger
        confirmLabel={t.spaceSettings.purgeConfirmLabel}
        loading={purgeSpace.isPending}
        confirmDisabled={purgeConfirmText !== space.name}
        body={
          <div className="space-y-4">
            <p>{t.spaceSettings.purgeDesc}</p>
            <label className="block">
              <span className="label">{t.spaceSettings.confirmNameLabel(space.name)}</span>
              <input
                className="input mt-1.5"
                value={purgeConfirmText}
                onChange={(event) => setPurgeConfirmText(event.target.value)}
                placeholder={space.name}
              />
            </label>
          </div>
        }
      />

      <ConfirmDialog
        open={deleteOpen}
        onClose={closeDeleteDialog}
        onConfirm={confirmDelete}
        title={t.spaceSettings.deleteConfirmTitle(space.name)}
        danger
        confirmLabel={t.spaceSettings.deleteConfirmLabel}
        loading={deleteSpace.isPending}
        confirmDisabled={deleteConfirmText !== space.name}
        body={
          <div className="space-y-4">
            <p>{t.spaceSettings.deleteDesc}</p>
            <label className="block">
              <span className="label">{t.spaceSettings.confirmNameLabel(space.name)}</span>
              <input
                className="input mt-1.5"
                value={deleteConfirmText}
                onChange={(event) => setDeleteConfirmText(event.target.value)}
                placeholder={space.name}
              />
            </label>
          </div>
        }
      />
    </div>
  )
}

function RetrievalSettingsCard() {
  const [generateAnswer, setGenerateAnswer] = useSpacePreference('ask', 'generateAnswer')
  const [asOf, setAsOf] = useSpacePreference('ask', 'asOf')
  const [topK, setTopK] = useSpacePreference('ask', 'topK')
  const [sourceTopK, setSourceTopK] = useSpacePreference('ask', 'sourceTopK')
  const [hideSensitive, setHideSensitive] = useSpacePreference('ask', 'hideSensitive')
  const [preferRecent, setPreferRecent] = useSpacePreference('ask', 'preferRecent')
  const [graphEnabled, setGraphEnabled] = useSpacePreference('ask', 'graphEnabled')

  const topKControl = useRef<HTMLDivElement>(null)
  const sourceTopKControl = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const control = topKControl.current
    if (!control) return
    const adjustTopK = (event: WheelEvent) => {
      if (event.ctrlKey || event.deltaY === 0) return
      event.preventDefault()
      setTopK((value) => Math.max(1, Math.min(100, value + (event.deltaY < 0 ? 1 : -1))))
    }
    control.addEventListener('wheel', adjustTopK, { passive: false })
    return () => control.removeEventListener('wheel', adjustTopK)
  }, [setTopK])

  useEffect(() => {
    const control = sourceTopKControl.current
    if (!control) return
    const adjustSourceTopK = (event: WheelEvent) => {
      if (event.ctrlKey || event.deltaY === 0) return
      event.preventDefault()
      setSourceTopK((value) => Math.max(0, Math.min(100, value + (event.deltaY < 0 ? 1 : -1))))
    }
    control.addEventListener('wheel', adjustSourceTopK, { passive: false })
    return () => control.removeEventListener('wheel', adjustSourceTopK)
  }, [setSourceTopK])

  const defaults = DEFAULT_SPACE_PREFERENCES.ask
  const hasCustomSettings = (
    generateAnswer !== defaults.generateAnswer
    || asOf !== defaults.asOf
    || topK !== defaults.topK
    || sourceTopK !== defaults.sourceTopK
    || hideSensitive !== defaults.hideSensitive
    || preferRecent !== defaults.preferRecent
    || graphEnabled !== defaults.graphEnabled
  )

  const resetSettings = () => {
    setGenerateAnswer(defaults.generateAnswer)
    setAsOf(defaults.asOf)
    setTopK(defaults.topK)
    setSourceTopK(defaults.sourceTopK)
    setHideSensitive(defaults.hideSensitive)
    setPreferRecent(defaults.preferRecent)
    setGraphEnabled(defaults.graphEnabled)
  }

  return (
    <Card>
      <CardTitle
        hint={hasCustomSettings ? (
          <button
            type="button"
            onClick={resetSettings}
            className="inline-flex h-7 items-center rounded-lg px-2.5 text-xs font-medium text-brand-cyan transition-colors hover:bg-secondary hover:text-foreground"
          >
            {t.ask.resetSettings}
          </button>
        ) : undefined}
      >
        {t.ask.settingsLabel}
      </CardTitle>

      <div className="divide-y divide-line/60 rounded-xl border border-line/75 bg-ink-700/30 px-4">
        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.generateAnswer}</span>
          <button
            type="button"
            role="switch"
            aria-checked={generateAnswer}
            aria-label={t.ask.generateAnswer}
            onClick={() => setGenerateAnswer((v) => !v)}
            className="inline-flex shrink-0 items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
          </button>
        </div>

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.asOfControlLabel}</span>
          <div className="flex items-center gap-1.5">
            <div
              className={`relative inline-flex h-7 items-center rounded-lg px-2 text-xs transition-colors hover:bg-selected/55 ${
                asOf ? 'font-medium text-foreground' : 'text-ghost hover:text-foreground'
              }`}
            >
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
                className="pointer-events-none whitespace-nowrap tabular-nums peer-focus-visible:underline peer-focus-visible:underline-offset-4"
              >
                {asOf || t.ask.asOfAny}
              </span>
            </div>
            {asOf && (
              <button
                type="button"
                aria-label={t.ask.clearAsOf}
                onClick={() => setAsOf('')}
                className="grid h-6 w-6 place-items-center rounded-md text-ghost transition hover:bg-selected hover:text-foreground"
              >
                <X aria-hidden="true" className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.topKControlLabel}</span>
          <div
            ref={topKControl}
            title={t.ask.topKHint}
            className="inline-flex h-7 w-[84px] cursor-ns-resize items-center justify-between rounded-[9px] border border-line/80 bg-ink-700/80 px-0.5"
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
              className="inline-flex flex-1 items-center justify-center text-xs font-medium tabular-nums text-slate-100"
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

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.sourceTopKControlLabel}</span>
          <div
            ref={sourceTopKControl}
            className="inline-flex h-7 w-[84px] cursor-ns-resize items-center justify-between rounded-[9px] border border-line/80 bg-ink-700/80 px-0.5"
          >
            <button
              type="button"
              aria-label={t.ask.decreaseSourceTopK}
              disabled={sourceTopK <= 0}
              onClick={() => setSourceTopK((v) => Math.max(0, v - 1))}
              className="grid h-5 w-5 place-items-center rounded-md text-ghost transition hover:bg-selected hover:text-foreground disabled:opacity-40"
            >
              <Minus aria-hidden="true" className="h-3 w-3" />
            </button>
            <output
              id="ask-source-top-k"
              aria-label={t.ask.sourceTopKLabel}
              className={`inline-flex flex-1 items-center justify-center text-xs font-medium tabular-nums ${
                sourceTopK === 0 ? 'text-ghost/75' : 'text-slate-100'
              }`}
            >
              {sourceTopK}
            </output>
            <button
              type="button"
              aria-label={t.ask.increaseSourceTopK}
              disabled={sourceTopK >= 100}
              onClick={() => setSourceTopK((v) => Math.min(100, v + 1))}
              className="grid h-5 w-5 place-items-center rounded-md text-ghost transition hover:bg-selected hover:text-foreground disabled:opacity-40"
            >
              <Plus aria-hidden="true" className="h-3 w-3" />
            </button>
          </div>
        </div>

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.hideSensitive}</span>
          <button
            type="button"
            role="switch"
            aria-checked={hideSensitive}
            aria-label={t.ask.hideSensitive}
            onClick={() => setHideSensitive((v) => !v)}
            className="inline-flex shrink-0 items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
          </button>
        </div>

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.preferRecent}</span>
          <button
            type="button"
            role="switch"
            aria-checked={preferRecent}
            aria-label={t.ask.preferRecent}
            onClick={() => setPreferRecent((v) => !v)}
            className="inline-flex shrink-0 items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
          </button>
        </div>

        <div className="flex items-center justify-between gap-4 py-3.5">
          <span className="text-sm font-medium text-slate-100">{t.ask.graphToggle}</span>
          <button
            type="button"
            role="switch"
            aria-checked={graphEnabled}
            aria-label={t.ask.graphToggle}
            onClick={() => setGraphEnabled((v) => !v)}
            className="inline-flex shrink-0 items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
          >
            <span aria-hidden="true" className="switch-track">
              <span className="switch-thumb" />
            </span>
          </button>
        </div>
      </div>
    </Card>
  )
}

function PolicySwitchRow({
  label,
  hint,
  checked,
  disabled,
  onChange,
}: {
  label: string
  hint: string
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className="flex items-center justify-between gap-4 py-3.5">
      <div className="min-w-0 space-y-0.5">
        <div className="text-sm font-medium text-slate-100">{label}</div>
        <p className="text-xs leading-relaxed text-ghost">{hint}</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className="inline-flex shrink-0 items-center rounded-full disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
      >
        <span aria-hidden="true" className="switch-track">
          <span className="switch-thumb" />
        </span>
      </button>
    </div>
  )
}
