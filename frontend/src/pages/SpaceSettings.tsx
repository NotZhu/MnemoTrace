import { useEffect, useId, useRef, useState, type CSSProperties, type FormEvent } from 'react'
import { Pencil } from 'lucide-react'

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
        <div className="border-b border-line/25 pb-3.5">
          <h3 className="text-[18px] font-normal tracking-[-0.015em] text-foreground">
            {t.spaceSettings.generalTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/25">
          <div className="flex flex-wrap items-center justify-between gap-4 py-[18px]">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-normal text-foreground">{t.spaceSettings.spaceRowLabel}</div>
              <p className="mt-1 text-[13px] leading-relaxed text-ghost/85">{t.spaceSettings.spaceRowHint}</p>
            </div>
            <div className="inline-flex shrink-0 items-center gap-1">
              <SpacePicker currentName={space.name} />
              <button
                type="button"
                onClick={startRename}
                disabled={updateSpace.isPending}
                aria-label={t.spaceSettings.renameSpace}
                className="grid h-8 w-8 place-items-center rounded-[9px] text-ghost/75 transition-colors hover:bg-selected/55 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan disabled:cursor-not-allowed disabled:opacity-50"
              >
                <Pencil className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-[18px]">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-normal text-foreground">{t.spaceSettings.timezoneLabel}</div>
              <p className="mt-1 text-[13px] leading-relaxed text-ghost/85">{t.spaceSettings.timezoneRowHint}</p>
            </div>
            <span className="shrink-0 text-[13.5px] tabular-nums text-ghost">
              {space.timezone}
            </span>
          </div>
        </div>
      </section>

      {/* 记忆策略（即时保存） */}
      <section className="mt-11">
        <div className="border-b border-line/25 pb-3.5">
          <h3 className="text-[18px] font-normal tracking-[-0.015em] text-foreground">
            {t.spaceSettings.policiesTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/25">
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

      <RetrievalSettingsSection />

      {/* 数据管理：零红框，柔和玫瑰红胶囊按钮 */}
      <section className="mt-11">
        <div className="border-b border-line/25 pb-3.5">
          <h3 className="text-[18px] font-normal tracking-[-0.015em] text-foreground">
            {t.spaceSettings.dangerTitle}
          </h3>
        </div>
        <div className="divide-y divide-line/25">
          <div className="flex flex-wrap items-center justify-between gap-4 py-[18px]">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-normal text-foreground">{t.spaceSettings.purgeTitle}</div>
              <p className="mt-1 max-w-xl text-[13px] leading-relaxed text-ghost/85">{t.spaceSettings.purgeDesc}</p>
            </div>
            <button type="button" className="settings-danger-pill" onClick={openPurgeDialog}>
              {t.spaceSettings.purgeBtn}
            </button>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-[18px]">
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-normal text-foreground">{t.spaceSettings.deleteTitle}</div>
              <p className="mt-1 max-w-xl text-[13px] leading-relaxed text-ghost/85">{t.spaceSettings.deleteDesc}</p>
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
        title={t.spaceSettings.purgeConfirmTitle}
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
        title={t.spaceSettings.deleteConfirmTitle}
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
        <label className="block">
          <span className="block text-[13.5px] leading-relaxed text-ghost">
            {t.spaceSettings.confirmNamePrefix}
            <span className="select-all break-all font-medium text-foreground">{spaceName}</span>
            {t.spaceSettings.confirmNameSuffix}
          </span>
          <input
            className="input mt-3"
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder={t.spaceSettings.confirmNamePlaceholder}
          />
        </label>
      }
    />
  )
}

function RetrievalSettingsSection() {
  const [topK, setTopK] = useSpacePreference('ask', 'topK')
  const [sourceTopK, setSourceTopK] = useSpacePreference('ask', 'sourceTopK')
  const [preferRecent, setPreferRecent] = useSpacePreference('ask', 'preferRecent')
  const [graphEnabled, setGraphEnabled] = useSpacePreference('ask', 'graphEnabled')

  const defaults = DEFAULT_SPACE_PREFERENCES.ask
  const hasCustomSettings = (
    topK !== defaults.topK
    || sourceTopK !== defaults.sourceTopK
    || preferRecent !== defaults.preferRecent
    || graphEnabled !== defaults.graphEnabled
  )

  const resetSettings = () => {
    setTopK(defaults.topK)
    setSourceTopK(defaults.sourceTopK)
    setPreferRecent(defaults.preferRecent)
    setGraphEnabled(defaults.graphEnabled)
  }

  return (
    <section className="mt-11">
      <div className="flex items-center justify-between border-b border-line/25 pb-3.5">
        <h3 className="text-[18px] font-normal tracking-[-0.015em] text-foreground">
          {t.ask.settingsLabel}
        </h3>
        <button
          type="button"
          onClick={resetSettings}
          disabled={!hasCustomSettings}
          className={`rounded-md bg-transparent px-2 py-0.5 text-xs font-medium text-brand-cyan transition-colors hover:text-foreground ${hasCustomSettings ? '' : 'invisible'}`}
        >
          {t.ask.resetSettings}
        </button>
      </div>

      <div className="divide-y divide-line/25">
        {/* N1 · 极简滑块 + 等宽数字 */}
        <div className="flex items-center justify-between gap-4 py-[18px]">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-normal text-foreground">{t.ask.topKControlLabel}</div>
            <p className="mt-1 text-[13px] leading-relaxed text-ghost/85">{t.ask.topKDesc}</p>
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
              className="min-w-[28px] text-right text-[13px] font-normal tabular-nums text-foreground/85"
            >
              {topK}
            </output>
          </div>
        </div>

        <div className="flex items-center justify-between gap-4 py-[18px]">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-normal text-foreground">{t.ask.sourceTopKControlLabel}</div>
            <p className="mt-1 text-[13px] leading-relaxed text-ghost/85">{t.ask.sourceTopKDesc}</p>
          </div>
          <div className="inline-flex shrink-0 items-center gap-3">
            <input
              type="range"
              min={0}
              max={topK}
              step={1}
              value={sourceTopK}
              aria-label={t.ask.sourceTopKLabel}
              style={{ '--slider-pct': `${((sourceTopK / topK) * 100).toFixed(1)}%` } as CSSProperties}
              onChange={(e) => setSourceTopK(Number(e.target.value))}
              className="range-slider w-[124px]"
            />
            <output
              id="ask-source-top-k"
              aria-label={t.ask.sourceTopKLabel}
              className={`min-w-[28px] text-right text-[13px] font-normal tabular-nums ${
                sourceTopK === 0 ? 'text-ghost/75' : 'text-foreground/85'
              }`}
            >
              {sourceTopK}
            </output>
          </div>
        </div>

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
    <div className="flex items-center justify-between gap-4 py-[18px]">
      <div className="min-w-0 flex-1">
        <div className="text-[14px] font-normal text-foreground">{label}</div>
        {hint && <p className="mt-1 text-[13px] leading-relaxed text-ghost/85">{hint}</p>}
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
