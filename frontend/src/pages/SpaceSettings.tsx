import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Copy, Eraser, Save, Trash2 } from 'lucide-react'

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
