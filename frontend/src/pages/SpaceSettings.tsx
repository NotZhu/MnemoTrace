import { useEffect, useId, useRef, useState, type CSSProperties, type FormEvent } from 'react'
import { Calendar, Pencil, X } from 'lucide-react'

import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { ConfirmDialog, Modal } from '../components/Modal'
import { SpacePicker } from '../components/SpacePicker'
import { toast } from '../components/Toast'
import {
  useCurrentSpace,
  useDeleteSpace,
  usePurgeSpace,
  useUpdateSpace,
} from '../hooks/queries'
import { newMessageId, type SpacePatch } from '../lib/api'
import { copy as t } from '../lib/copy'
import { currentSession, isCurrentSession } from '../store/auth'
import { DEFAULT_SPACE_PREFERENCES, useSpacePreference } from '../store/preferences'

export default function SpaceSettings() {
  const spaceQuery = useCurrentSpace()
  const updateSpace = useUpdateSpace()
  const purgeSpace = usePurgeSpace()
  const deleteSpace = useDeleteSpace()

  const renameInputId = useId()
  const [editingName, setEditingName] = useState(false)
  const [nameDraft, setNameDraft] = useState('')
  const nameInputRef = useRef<HTMLInputElement>(null)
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
    if (spaceSwitched) {
      syncedSpaceId.current = space.space_id
      setEditingName(false)
      setNameDraft(space.name)
    } else if (!editingName) {
      setNameDraft(space.name)
    }
  }, [space, editingName])

  useEffect(() => {
    if (!editingName) return
    nameInputRef.current?.focus()
    nameInputRef.current?.select()
  }, [editingName])

  if (!space) {
    if (spaceQuery.isError) {
      return (
        <div className="flex flex-1 flex-col gap-6">
          <PageHeader title={t.spaceSettings.title} />
          <ErrorState
            message={(spaceQuery.error as Error).message}
            isRetrying={spaceQuery.isFetching}
            onRetry={() => { void spaceQuery.refetch() }}
          />
        </div>
      )
    }
    return (
      <div className="flex flex-1 flex-col gap-6">
        <PageHeader title={t.spaceSettings.title} />
        <Spinner fullArea />
      </div>
    )
  }

  const commitPatch = async (patch: SpacePatch, options?: { onDone?: () => void; silent?: boolean }) => {
    const session = currentSession()
    try {
      const updated = await updateSpace.save(patch)
      if (!updated || !isCurrentSession(session)) return
      if (patch.name !== undefined) setNameDraft(updated.name)
      options?.onDone?.()
      if (!options?.silent) toast.success(t.spaceSettings.saved)
    } catch (error) {
      if (isCurrentSession(session)) toast.error((error as Error).message)
    }
  }

  const startRename = () => {
    setNameDraft(space.name)
    setEditingName(true)
  }

  const submitRename = (event: FormEvent) => {
    event.preventDefault()
    const trimmed = nameDraft.trim()
    if (!trimmed) {
      toast.error(t.spaceSettings.nameRequired)
      return
    }
    if (trimmed === space.name) {
      setEditingName(false)
      return
    }
    void commitPatch({ name: trimmed }, { onDone: () => setEditingName(false) })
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
    <div className="mx-auto w-full max-w-[920px] pb-16 pt-2">
      <PageHeader title={t.spaceSettings.title} />

      {spaceQuery.isError && (
        <div className="mb-6">
          <ErrorState
            message={(spaceQuery.error as Error).message}
            isRetrying={spaceQuery.isFetching}
            onRetry={() => { void spaceQuery.refetch() }}
          />
        </div>
      )}

      {/* 常规：S1 单行合并（切换 + 新建 + 行内重命名） */}
      <section>
        <div className="border-b border-line/35 pb-2.5">
          <h3 className="text-[13px] font-semibold tracking-[-0.01em] text-foreground">
            {t.spaceSettings.generalTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/35">
          <div className="flex flex-wrap items-center justify-between gap-4 py-4">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-medium text-foreground">{t.spaceSettings.spaceRowLabel}</div>
              <p className="mt-0.5 text-[12.5px] leading-relaxed text-ghost">{t.spaceSettings.spaceRowHint}</p>
            </div>
            <div className="inline-flex shrink-0 items-center gap-1.5">
              <SpacePicker currentName={space.name} />
              <button
                type="button"
                onClick={startRename}
                disabled={updateSpace.isPending}
                aria-label={t.spaceSettings.renameSpace}
                className="grid h-8 w-8 place-items-center rounded-lg text-ghost transition-colors hover:bg-selected/60 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan disabled:cursor-not-allowed disabled:opacity-50"
              >
                <Pencil className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* 记忆策略（即时保存） */}
      <section className="mt-9">
        <div className="border-b border-line/35 pb-2.5">
          <h3 className="text-[13px] font-semibold tracking-[-0.01em] text-foreground">
            {t.spaceSettings.policiesTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/35">
          <SwitchRow
            label={t.spaceSettings.memoryDecayLabel}
            hint={t.spaceSettings.memoryDecayHint}
            checked={space.memory_decay}
            disabled={updateSpace.isPending}
            onChange={(next) => { void commitPatch({ memory_decay: next }, { silent: true }) }}
          />
          <SwitchRow
            label={t.spaceSettings.profileAutoRefreshLabel}
            hint={t.spaceSettings.profileAutoRefreshHint}
            checked={space.profile_auto_refresh}
            disabled={updateSpace.isPending}
            onChange={(next) => { void commitPatch({ profile_auto_refresh: next }, { silent: true }) }}
          />
          <SwitchRow
            label={t.spaceSettings.sessionSummaryLabel}
            hint={t.spaceSettings.sessionSummaryHint}
            checked={space.session_summary_enabled}
            disabled={updateSpace.isPending}
            onChange={(next) => { void commitPatch({ session_summary_enabled: next }, { silent: true }) }}
          />
        </div>
      </section>

      {/* 检索设置：D1 纯文字日期 + N1 极简滑块 */}
      <RetrievalSettingsSection />

      {/* 数据管理：零红框，柔和玫瑰红胶囊按钮 */}
      <section className="mt-10">
        <div className="border-b border-line/35 pb-2.5">
          <h3 className="text-[13px] font-semibold tracking-[-0.01em] text-foreground">
            {t.spaceSettings.dangerTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/35">
          <div className="flex flex-wrap items-center justify-between gap-4 py-4">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-medium text-foreground">{t.spaceSettings.purgeTitle}</div>
              <p className="mt-0.5 max-w-xl text-[12.5px] leading-relaxed text-ghost">{t.spaceSettings.purgeDesc}</p>
            </div>
            <button type="button" className="settings-danger-pill" onClick={openPurgeDialog}>
              {t.spaceSettings.purgeBtn}
            </button>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-4">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-medium text-foreground">{t.spaceSettings.deleteTitle}</div>
              <p className="mt-0.5 max-w-xl text-[12.5px] leading-relaxed text-ghost">{t.spaceSettings.deleteDesc}</p>
            </div>
            <button
              type="button"
              className="settings-danger-pill"
              onClick={() => {
                setDeleteConfirmText('')
                setDeleteOpen(true)
              }}
            >
              {t.spaceSettings.deleteBtn}
            </button>
          </div>
        </div>
      </section>

      <Modal
        open={editingName}
        title={t.spaceSettings.renameSpace}
        size="sm"
        compact
        onClose={() => {
          if (updateSpace.isPending) return
          setEditingName(false)
          setNameDraft(space.name)
        }}
      >
        {editingName && (
          <form onSubmit={submitRename} noValidate className="space-y-4" aria-busy={updateSpace.isPending}>
            <div className="space-y-1.5">
              <label htmlFor={renameInputId} className="block text-xs font-medium text-ghost">
                {t.spaceSettings.nameLabel}
              </label>
              <input
                id={renameInputId}
                ref={nameInputRef}
                className="h-9 w-full rounded-[10px] border border-line/55 bg-ink-700/75 px-3 text-base sm:text-[13px] text-foreground outline-none"
                autoFocus
                autoComplete="off"
                autoCorrect="off"
                spellCheck={false}
                required
                maxLength={128}
                value={nameDraft}
                disabled={updateSpace.isPending}
                onChange={(event) => setNameDraft(event.target.value)}
              />
            </div>
            <div className="flex flex-wrap items-center justify-end gap-2 pt-0.5">
              <Button
                type="button"
                variant="subtle"
                size="sm"
                disabled={updateSpace.isPending}
                onClick={() => {
                  setEditingName(false)
                  setNameDraft(space.name)
                }}
              >
                {t.common.cancel}
              </Button>
              <Button
                type="submit"
                variant="accent"
                size="sm"
                loading={updateSpace.isPending}
                disabled={!nameDraft.trim()}
              >
                {t.spaceSettings.save}
              </Button>
            </div>
          </form>
        )}
      </Modal>

      <SpaceNameConfirmDialog
        open={purgeOpen}
        onClose={closePurgeDialog}
        onConfirm={confirmPurge}
        title={t.spaceSettings.purgeConfirmTitle(space.name)}
        description={t.spaceSettings.purgeDesc}
        confirmLabel={t.spaceSettings.purgeConfirmLabel}
        spaceName={space.name}
        value={purgeConfirmText}
        onChange={setPurgeConfirmText}
        loading={purgeSpace.isPending}
      />

      <SpaceNameConfirmDialog
        open={deleteOpen}
        onClose={closeDeleteDialog}
        onConfirm={confirmDelete}
        title={t.spaceSettings.deleteConfirmTitle(space.name)}
        description={t.spaceSettings.deleteDesc}
        confirmLabel={t.spaceSettings.deleteConfirmLabel}
        spaceName={space.name}
        value={deleteConfirmText}
        onChange={setDeleteConfirmText}
        loading={deleteSpace.isPending}
      />
    </div>
  )
}

function SpaceNameConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  description,
  confirmLabel,
  spaceName,
  value,
  onChange,
  loading,
}: {
  open: boolean
  onClose: () => void
  onConfirm: () => void
  title: string
  description: string
  confirmLabel: string
  spaceName: string
  value: string
  onChange: (next: string) => void
  loading: boolean
}) {
  return (
    <ConfirmDialog
      open={open}
      onClose={onClose}
      onConfirm={onConfirm}
      title={title}
      danger
      confirmLabel={confirmLabel}
      loading={loading}
      confirmDisabled={value !== spaceName}
      body={
        <div className="space-y-4">
          <p>{description}</p>
          <label className="block">
            <span className="label">{t.spaceSettings.confirmNameLabel(spaceName)}</span>
            <input
              className="input mt-1.5"
              value={value}
              onChange={(event) => onChange(event.target.value)}
              placeholder={spaceName}
            />
          </label>
        </div>
      }
    />
  )
}

function RetrievalSettingsSection() {
  const [generateAnswer, setGenerateAnswer] = useSpacePreference('ask', 'generateAnswer')
  const [asOf, setAsOf] = useSpacePreference('ask', 'asOf')
  const [topK, setTopK] = useSpacePreference('ask', 'topK')
  const [sourceTopK, setSourceTopK] = useSpacePreference('ask', 'sourceTopK')
  const [hideSensitive, setHideSensitive] = useSpacePreference('ask', 'hideSensitive')
  const [preferRecent, setPreferRecent] = useSpacePreference('ask', 'preferRecent')
  const [graphEnabled, setGraphEnabled] = useSpacePreference('ask', 'graphEnabled')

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
    <section className="mt-9">
      <div className="flex items-center justify-between border-b border-line/35 pb-2.5">
        <h3 className="text-[13px] font-semibold tracking-[-0.01em] text-foreground">
          {t.ask.settingsLabel}
        </h3>
        {hasCustomSettings && (
          <button
            type="button"
            onClick={resetSettings}
            className="rounded-md px-2 py-0.5 text-xs font-medium text-brand-cyan transition-colors hover:bg-selected/60 hover:text-foreground"
          >
            {t.ask.resetSettings}
          </button>
        )}
      </div>

      <div className="divide-y divide-line/35">
        <SwitchRow
          label={t.ask.generateAnswer}
          hint={t.ask.generateAnswerHint}
          checked={generateAnswer}
          onChange={setGenerateAnswer}
        />

        {/* D1 · 纯文字无边框日期触发器 */}
        <div className="flex items-center justify-between gap-4 py-4">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-medium text-foreground">{t.ask.asOfControlLabel}</div>
            <p className="mt-0.5 text-[12.5px] leading-relaxed text-ghost">{t.ask.asOfDesc}</p>
          </div>
          <div className="inline-flex shrink-0 items-center gap-1">
            <div
              className={`relative inline-flex h-8 items-center gap-1.5 rounded-lg px-2 text-[13.5px] transition-colors hover:bg-selected/55 ${
                asOf ? 'font-medium text-foreground' : 'text-ghost hover:text-foreground'
              }`}
            >
              <Calendar aria-hidden="true" className="h-3.5 w-3.5 shrink-0 opacity-75" />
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

        {/* N1 · 极简滑块 + 等宽数字 */}
        <div className="flex items-center justify-between gap-4 py-4">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-medium text-foreground">{t.ask.topKControlLabel}</div>
            <p className="mt-0.5 text-[12.5px] leading-relaxed text-ghost">{t.ask.topKDesc}</p>
          </div>
          <div className="inline-flex shrink-0 items-center gap-3">
            <input
              type="range"
              min={1}
              max={100}
              step={1}
              value={topK}
              aria-label={t.ask.topKLabel}
              style={{ '--slider-pct': `${(((topK - 1) / 99) * 100).toFixed(1)}%` } as CSSProperties}
              onChange={(e) => setTopK(Number(e.target.value))}
              className="range-slider w-[124px]"
            />
            <output
              id="ask-top-k"
              aria-label={t.ask.topKLabel}
              className="min-w-[28px] text-right text-[13px] font-medium tabular-nums text-foreground"
            >
              {topK}
            </output>
          </div>
        </div>

        <div className="flex items-center justify-between gap-4 py-4">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-medium text-foreground">{t.ask.sourceTopKControlLabel}</div>
            <p className="mt-0.5 text-[12.5px] leading-relaxed text-ghost">{t.ask.sourceTopKDesc}</p>
          </div>
          <div className="inline-flex shrink-0 items-center gap-3">
            <input
              type="range"
              min={0}
              max={100}
              step={1}
              value={sourceTopK}
              aria-label={t.ask.sourceTopKLabel}
              style={{ '--slider-pct': `${sourceTopK}%` } as CSSProperties}
              onChange={(e) => setSourceTopK(Number(e.target.value))}
              className="range-slider w-[124px]"
            />
            <output
              id="ask-source-top-k"
              aria-label={t.ask.sourceTopKLabel}
              className={`min-w-[28px] text-right text-[13px] font-medium tabular-nums ${
                sourceTopK === 0 ? 'text-ghost/75' : 'text-foreground'
              }`}
            >
              {sourceTopK}
            </output>
          </div>
        </div>

        <SwitchRow
          label={t.ask.hideSensitive}
          hint={t.ask.hideSensitiveHint}
          checked={hideSensitive}
          onChange={setHideSensitive}
        />
        <SwitchRow
          label={t.ask.preferRecent}
          hint={t.ask.preferRecentHint}
          checked={preferRecent}
          onChange={setPreferRecent}
        />
        <SwitchRow
          label={t.ask.graphToggle}
          hint={t.ask.graphToggleHint}
          checked={graphEnabled}
          onChange={setGraphEnabled}
        />
      </div>
    </section>
  )
}

function SwitchRow({
  label,
  hint,
  checked,
  disabled,
  onChange,
}: {
  label: string
  hint?: string
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className="flex items-center justify-between gap-4 py-4">
      <div className="min-w-0 flex-1">
        <div className="text-[14px] font-medium text-foreground">{label}</div>
        {hint && <p className="mt-0.5 text-[12.5px] leading-relaxed text-ghost">{hint}</p>}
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
